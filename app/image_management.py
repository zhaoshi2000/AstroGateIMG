"""Private fixed operations consumed by the authenticated AstroGate admin backend."""

import base64
import json
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.admin_api import KEY_COLUMNS, MAX_ADMIN_CONCURRENCY, KeyCreation, issue_key


Identifier = Annotated[str, Path(pattern=r'^[0-9a-f]{24}$')]
ProgressId = Annotated[str, Path(pattern=r'^[A-Za-z0-9-]{1,80}$')]
Page = Annotated[int, Query(ge=1, le=1_000_000)]
PageSize = Annotated[int, Query(ge=1, le=100)]
Search = Annotated[str, Query(max_length=160)]
ShortFilter = Annotated[str, Query(max_length=48)]
INDEX = range(8)
EXTENSIONS = ('png', 'jpg', 'webp')


class NewKey(KeyCreation):
    model_config = ConfigDict(extra='forbid', strict=True)


class KeySettings(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    max_concurrency: int = Field(ge=1, le=MAX_ADMIN_CONCURRENCY)
    credit_exempt: bool


class RefreshAccounts(BaseModel):
    model_config = ConfigDict(extra='forbid')
    account_ids: list[Annotated[str, Field(pattern=r'^[0-9a-f]{20}$')]] = Field(default_factory=list, max_length=300)


def save_references(directory, job_id, decoded):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    written = []
    try:
        for index, (item, _) in enumerate(decoded):
            extension = item['filename'].split('.')[-1]
            path = directory / f'{job_id}-{index}.{extension}'
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as file:
                written.append(path)
                file.write(base64.b64decode(item['b64_json'], validate=True))
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise


def sync_status(directory):
    unknown = {'last_run_at': None, 'timer_active': None, 'result': 'unknown',
               'error': '尚未取得同步任务执行记录', 'interval_seconds': 120, 'stale': True}
    try:
        record = json.loads((directory / 'image-admin-sync.json').read_bytes())
        if record['result'] not in ('success', 'failed'):
            return unknown
        finished = datetime.fromisoformat(record['last_run_at'])
        values = {key: record.get(key, fallback) for key, fallback in unknown.items()}
        values['stale'] = (datetime.now(timezone.utc) - finished).total_seconds() > 360
        return values
    except (OSError, KeyError, ValueError, TypeError):
        return unknown


JOB_JOIN = ''' FROM generation_jobs j JOIN users u ON j.user_id=u.id
               LEFT JOIN admin_api_keys k ON j.api_key_id=k.id
               LEFT JOIN image_history h ON j.id=h.id '''
JOB_FIELDS = '''j.id,u.username,u.email,j.source,j.status,k.name AS key_name,
                COALESCE(j.model,h.model) AS model,j.created_at,COALESCE(j.finished_at,h.created_at) AS finished_at,
                j.credits_cost,j.error_message,h.id IS NOT NULL AS has_result,
                COALESCE(j.reference_count,h.reference_count) AS reference_count'''


def management_router(*, config, database, now_iso, hash_token, upstream_accounts, refresh,
                      refresh_progress, upstream_request, models, edit_model, admission,
                      generate, failure_reason, result_file):
    def authenticate(authorization: Annotated[str | None, Header()] = None):
        expected = config.image_admin_service_token
        if len(expected) < 32 or not secrets.compare_digest((authorization or '').encode(), ('Bearer ' + expected).encode()):
            raise HTTPException(401, '管理凭据无效')
        with database() as db:
            row = db.execute('SELECT id,username FROM users WHERE username=? AND is_admin=1',
                             (config.admin_username,)).fetchone()
        if not row:
            raise HTTPException(403, '本站管理员未配置')
        return dict(row)

    router = APIRouter(prefix='/internal/image-admin', dependencies=[Depends(authenticate)], include_in_schema=False)
    refs_dir = config.data_dir / 'audit-references'
    refresh_requests = {}
    refresh_times = {}

    @router.get('/overview')
    async def overview():
        accounts = await upstream_accounts()
        available = sum(a['status'] == '正常' and a['image_quota'] > 0 for a in accounts['items'])
        with database() as db:
            running = db.execute("SELECT COUNT(*) FROM generation_jobs WHERE status='pending'").fetchone()[0]
        return {'account_count': len(accounts['items']), 'available_count': available,
                'quota_total': accounts['stats']['image_quota'], 'quota_queried_at': accounts['queried_at'],
                'running_jobs': running, 'sync': sync_status(config.data_dir), 'max_concurrency': MAX_ADMIN_CONCURRENCY}

    @router.get('/keys')
    def list_keys(user=Depends(authenticate)):
        with database() as db:
            rows = db.execute(f'SELECT {KEY_COLUMNS} FROM admin_api_keys WHERE user_id=? ORDER BY created_at DESC',
                              (user['id'],)).fetchall()
        return {'items': [dict(row) for row in rows], 'max_concurrency': MAX_ADMIN_CONCURRENCY}

    @router.post('/keys', status_code=201)
    def add_key(body: NewKey, user=Depends(authenticate)):
        with database() as db:
            return issue_key(db, body, user['id'], hash_token, now_iso())

    @router.patch('/keys/{key_id}')
    def update_key(key_id: Identifier, body: KeySettings, user=Depends(authenticate)):
        with database() as db:
            changed = db.execute('UPDATE admin_api_keys SET max_concurrency=?,credit_exempt=? WHERE id=? AND user_id=? AND revoked_at IS NULL',
                                 (body.max_concurrency, body.credit_exempt, key_id, user['id'])).rowcount
            if not changed:
                raise HTTPException(404, '未找到有效密钥')
            return {'item': dict(db.execute(f'SELECT {KEY_COLUMNS} FROM admin_api_keys WHERE id=?', (key_id,)).fetchone())}

    @router.delete('/keys/{key_id}')
    def revoke_key(key_id: Identifier, user=Depends(authenticate)):
        with database() as db:
            changed = db.execute('UPDATE admin_api_keys SET revoked_at=COALESCE(revoked_at,?) WHERE id=? AND user_id=?',
                                 (now_iso(), key_id, user['id'])).rowcount
            if not changed:
                raise HTTPException(404, '未找到密钥')
        return {'ok': True}

    @router.get('/accounts')
    async def list_accounts(page: Page = 1, page_size: PageSize = 30, q: Search = '', status: ShortFilter = '', plan: ShortFilter = ''):
        accounts = await upstream_accounts()
        items = [a for a in accounts['items'] if (not status or a['status'] == status)
                 and (not plan or a['plan_type'].casefold() == plan.casefold())
                 and (q.casefold() in a['email'].casefold() or q.casefold() in a['id'])]
        start = (page - 1) * page_size
        return {'items': [{**a, 'last_refreshed_at': refresh_times.get(a['id'])} for a in items[start:start+page_size]],
                'total': len(items), 'queried_at': accounts['queried_at']}

    @router.post('/accounts/refresh')
    async def start_refresh(body: RefreshAccounts, request: Request):
        now = time.monotonic()
        for progress_id, (_, started) in list(refresh_requests.items()):
            if now - started > 3600:
                del refresh_requests[progress_id]
        if not body.account_ids:
            body.account_ids = [item['id'] for item in (await upstream_accounts())['items']]
            if not body.account_ids:
                raise HTTPException(400, '没有可刷新的账号')
        result = await refresh(body, request)
        refresh_requests[result['progress_id']] = (body.account_ids, now)
        return result

    @router.get('/accounts/refresh/{progress_id}')
    async def check_refresh(progress_id: ProgressId):
        progress = await refresh_progress(progress_id)
        if progress.get('done'):
            tracked = refresh_requests.pop(progress_id, None)
            if tracked and not (progress.get('error_count') or progress.get('error')):
                stamp = now_iso()
                refresh_times.update(dict.fromkeys(tracked[0], stamp))
        return progress

    def public_job(row):
        item = dict(row)
        item['duration_seconds'] = None
        if item['finished_at']:
            try:
                elapsed = datetime.fromisoformat(item['finished_at']) - datetime.fromisoformat(item['created_at'])
                item['duration_seconds'] = round(max(0, elapsed.total_seconds()), 2)
            except (TypeError, ValueError):
                pass
        item['has_result'] = bool(item['has_result'])
        if item['error_message']:
            detail = item['error_message']
            reason = failure_reason(detail)
            if '上游生成失败' in reason:
                reason = '上游生成失败'
                if '超时' in detail or 'timeout' in detail.lower():
                    reason = '图片节点响应超时'
                elif '连接' in detail or 'connect' in detail.lower():
                    reason = '图片节点连接失败'
                elif '未返回图片' in detail:
                    reason = '图片节点未返回图片'
            item['error_message'] = reason.replace('，积分已退回', '') if not item['credits_cost'] else reason
        return item

    @router.get('/jobs')
    def list_jobs(page: Page = 1, page_size: PageSize = 30, q: Search = '', status: ShortFilter = '',
                  source: ShortFilter = '', model: ShortFilter = ''):
        clauses, values = [], []
        for column, value, allowed in (
                ('j.status', status, ('succeeded','pending','failed')), ('j.source', source, ('api','web','console')),
                ('COALESCE(j.model,h.model)', model, {item['id'] for item in models})):
            if value:
                if value not in allowed:
                    raise HTTPException(422, '筛选条件无效')
                clauses.append(column + '=?')
                values.append(value)
        if q.strip():
            clauses.append('(instr(lower(j.id),?) OR instr(lower(u.username),?) OR instr(lower(u.email),?) OR instr(lower(k.name),?))')
            values.extend([q.strip().lower()] * 4)
        clause = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with database() as db:
            db.execute('BEGIN')
            count = db.execute('SELECT count(*)' + JOB_JOIN + clause, values).fetchone()[0]
            rows = db.execute('SELECT ' + JOB_FIELDS + JOB_JOIN + clause + ' ORDER BY j.created_at DESC,j.id DESC LIMIT ? OFFSET ?',
                              [*values, page_size, (page - 1) * page_size]).fetchall()
        return {'items': [public_job(row) for row in rows], 'total': count}

    @router.get('/jobs/{job_id}')
    def job_detail(job_id: Identifier):
        with database() as db:
            row = db.execute('SELECT ' + JOB_FIELDS + ', COALESCE(j.prompt,h.prompt) AS prompt' + JOB_JOIN + ' WHERE j.id=?',
                             (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, '任务不存在')
        item = public_job(row)
        item['stored_reference_indices'] = [i for i in INDEX if any((refs_dir / f'{job_id}-{i}.{ext}').is_file() for ext in EXTENSIONS)]
        return item

    @router.get('/jobs/{job_id}/result')
    def image(job_id: Identifier):
        return result_file(job_id)

    @router.get('/jobs/{job_id}/references/{index}')
    def reference(job_id: Identifier, index: Annotated[int, Path(ge=0, le=7)]):
        for ext in EXTENSIONS:
            file = refs_dir / f'{job_id}-{index}.{ext}'
            if file.is_file():
                return FileResponse(file, media_type='image/' + ('jpeg' if ext == 'jpg' else ext), headers={'Cache-Control': 'no-store'})
        raise HTTPException(404, '参考图未保存或已清理')

    @router.get('/models')
    async def list_models():
        upstream = await upstream_request('GET', '/v1/models')
        listed = {row['id'] for row in upstream.get('data', []) if isinstance(row, dict) and isinstance(row.get('id'), str)}
        return {'items': [{**item, 'available': item['id'] in listed} for item in models], 'queried_at': now_iso()}

    class GenerationTest(edit_model):
        model_config = ConfigDict(extra='forbid')

    @router.post('/generate')
    async def run_test(body: GenerationTest, idempotency_key: Annotated[str, Header(pattern=r'^[A-Za-z0-9_.:-]{1,120}$')],
                       user=Depends(authenticate)):
        references = list(body.image_data_urls)
        if body.image_data_url:
            references.append(body.image_data_url)
        with admission.slot(user['id']):
            result = await generate(body, references, user, idempotency_key, source='console')
        item = result['item']
        return {'id': item['id'], 'credits': result['credits'], 'credits_cost': item['credits_cost'], 'output_size': item['output_size']}

    return router
