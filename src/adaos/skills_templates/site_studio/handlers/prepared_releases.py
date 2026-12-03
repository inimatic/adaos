"""Thin Site Studio tools over Core's immutable release/domain protocol."""
from datetime import datetime,timezone
import hashlib
from adaos.sdk import access,public_sites
from .publication import context


def date_label(value):
    return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(timezone.utc).strftime('%d.%m.%Y %H:%M UTC') if value else '—'


def query(offset=0,limit=50):
    access.require('public_sites.read')
    result=public_sites.list_prepared_releases(**context(),offset=offset,limit=limit)
    result['schema']='site_studio.prepared_release_library_view.v1'
    domains=result.get('domains') or []
    for row in result.get('items') or []:
        row.update(schema='site_studio.prepared_release_view.v1',title='Версия '+str(row['version']),prepared_at_text=date_label(row['prepared_at']),
            domains_text=', '.join(d['hostname'] for d in domains if d.get('release_id')==row['release_id']) or 'Не опубликована')
    for row in domains:
        row.update(schema='site_studio.domain_assignment_view.v1',version_text=('Версия '+str(row['version'])) if row.get('version') is not None else 'Прежняя публикация, вне каталога',
                   prepared_at_text=date_label(row.get('prepared_at')),published_at_text=date_label(row.get('published_at')))
    result['has_domains']=bool(domains)
    result.update(offset=offset,previous_offset=max(0,offset-limit),has_previous=offset>0,has_next=result.get('next_offset') is not None)
    result['availability_text']='Готовые версии не меняются при редактировании черновика. Выберите версию и домен для публикации.' if result.get('available') else 'Каталог версий требует обновления службы публикации Root. Существующие публикации продолжают работать.'
    if result.get('available') and result.get('can_publish') is False:
        result['availability_text']='Предыдущая публикация требует сверки на Root. Новые версии можно подготавливать, но переключение доменов пока недоступно.' if result.get('reason_code')=='publication_reconciliation_required' else 'Подготовка версий доступна. Для независимой публикации по доменам сначала требуется обновление сервиса выдачи сайта.'
    return result


def prepare(expected_revision_id,expected_source_digest):
    access.require('public_sites.prepare')
    result=public_sites.prepare_release(**context(),expected_revision_id=expected_revision_id,expected_source_digest=expected_source_digest)
    release=result['release']
    release.update(schema='site_studio.prepared_release_view.v1',title='Версия '+str(release['version']),prepared_at_text=date_label(release['prepared_at']))
    return result


def publish(release_id,hostname,expected_assignment_digest='',confirmed=False):
    access.require('public_sites.publish')
    if confirmed is not True:raise ValueError('Подтвердите выбранную версию и домен публикации')
    invocation=access.invocation() or {};request_id=str(invocation.get('request_id') or '')
    if not request_id:raise ValueError('Publication request identity is required')
    scoped=context()
    operation_id='psdomain_'+hashlib.sha256((scoped['project_id']+'|'+release_id+'|'+hostname+'|'+request_id).encode()).hexdigest()[:32]
    plan=public_sites.prepare_domain_publication(**scoped,operation_id=operation_id,release_id=release_id,
        hostname=hostname,expected_assignment_digest=expected_assignment_digest or None)
    if plan['status'] not in {'prepared','published'}:
        raise ValueError('Предыдущее действие требует проверки на Root; повторная публикация не запускается')
    return public_sites.publish_domain_release(**scoped,operation_id=operation_id,plan_digest=plan['plan_digest'],confirmed=True)
