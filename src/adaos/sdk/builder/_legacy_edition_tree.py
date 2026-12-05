"""Frozen presentation adapter for released Builder packages using project_release_lineage.

New packages render edition_facts.v1 inside their own versioned application.
"""
from copy import deepcopy


def project_release_lineage(nodes, *, lifecycle, workflow, positions=None):
    rows = deepcopy(nodes)
    runtime = lifecycle.get('runtime') or {}
    candidate = lifecycle.get('candidate') or {}
    delivery = workflow.get('delivery') or {}
    current_candidate = delivery.get('candidate_id')
    allowed = {item.get('command') for item in (workflow.get('workflow_description') or {}).get('allowed_commands', [])}
    can_publish = bool(allowed & {'accept_verification', 'start_trial', 'accept_trial', 'begin_publication'})
    if 'workflow_description' not in workflow:
        capabilities = workflow.get('capabilities') or {}
        can_publish = any(capabilities.get(key) for key in ('can_decide_candidate', 'can_publish'))
    selected = runtime.get('release_digest')
    stage = 'Stable' if runtime.get('admission_kind') == 'stable' else 'Beta'
    automation = workflow.get('automation') or {}
    retained = bool(automation.get('snapshot_path') or automation.get('snapshot_task_id'))

    def visit(row, dev_version):
        if row.get('kind') == 'automation_result' and row.get('lineageInferred'):
            row.update(status='Source not linked', canPreview=False, canOpenAutomation=False,
                       summary='This release has no retained link to an editable Automation result. Its version does not identify the current DEV head.')
        elif (row.get('kind') == 'automation_result' and not retained and dev_version and row.get('version')
              and str(row['version']) != str(dev_version)):
            row.update(canPreview=False, canOpenAutomation=False)
            row.setdefault('status', 'Source snapshot unavailable')
            row.setdefault('summary', 'The current DEV version differs from this Automation result, which has no retained source snapshot.')
        if row.get('kind') == 'publication_release':
            meta = (row.get('evidence') or {}).get('meta') or {}
            digest = row.get('release_digest') or meta.get('release_digest') or row.get('release')
            row_candidate = row.get('candidate_id') or meta.get('candidate_id')
            exact_selected = bool(selected and digest == selected)
            candidate_digest = delivery.get('release_digest')
            if not candidate_digest and candidate.get('candidate_id') == current_candidate:
                candidate_digest = candidate.get('release_digest')
            exact_candidate = bool(current_candidate and digest and candidate_digest == digest
                                   and (not row_candidate or row_candidate == current_candidate))
            row['canOpenPublication'] = bool(lifecycle.get('available') is not False and can_publish
                                             and exact_candidate and not row.get('lineageInferred'))
            if exact_selected:
                row.update(status=stage.lower(), selected=True, release_digest=selected,
                           title=f"{stage} {runtime.get('version')}")
        for child in row.get('children') or []:
            visit(child, dev_version)
    for row in rows:
        visit(row, row.get('version'))
        if selected and not positions:
            row['subtitle'] = f"Installed: {stage} {runtime.get('version')}"
    versions = positions or {}
    if not versions:
        return rows
    development = _edition_group('development', 'Development', 'Разработка')
    maintenance = _edition_group('maintenance', 'Stable maintenance', 'Поддержка Stable')
    public = _edition_group('distribution', 'Public releases', 'Публичные релизы')
    groups = {'development': development, 'maintenance': maintenance}
    if versions.get('alpha'):
        development['children'].append(_edition_row('alpha', f"Alpha {versions['alpha']}", 'Editable project version in DEV.',
                                                    'Версия проекта в рабочей копии DEV.'))
    historical = []
    current_tracks = set()
    for beta in versions.get('private_betas', []):
        track = beta.get('track')
        row = _edition_row('beta-' + beta['candidate_id'], f"Private Beta {beta['version']}",
                           'Private test candidate.', 'Кандидат для закрытого тестирования.')
        row.update(candidate_id=beta['candidate_id'], release_digest=beta['release_digest'])
        if track not in groups:
            en, ru = 'The original release did not record an approved track.', 'В исходном релизе линия разработки не указана.'
        elif track == 'maintenance' and beta.get('base_release_digest') != versions.get('digest'):
            en, ru = 'Based on a previous public Stable.', 'Основана на предыдущей версии Public Stable.'
        elif track in current_tracks:
            en, ru = 'A later candidate was admitted on this track.', 'На эту линию уже принят более новый кандидат.'
        else:
            if beta.get('availability') == 'unavailable':
                en, ru = 'The local Beta runtime is unavailable.', 'Локальная среда этой Beta недоступна.'
                row.update(subtitle=en, subtitle_i18n={'values': {'en': en, 'ru': ru}})
            groups[track]['children'].append(row)
            current_tracks.add(track)
            continue
        row.update(subtitle=en, subtitle_i18n={'values': {'en': en, 'ru': ru}})
        historical.append(row)
    if versions.get('stable'):
        base = _edition_row('maintenance-base', f"Public Stable {versions['stable']}",
                            'Base for critical fixes.', 'Исходная версия для критических исправлений.')
        base['release_digest'] = versions['digest']
        maintenance['children'].insert(0, base)
        parent = versions.get('parent')
        en = 'Published release.'
        ru = 'Опубликованный релиз.'
        if parent:
            en = f"Published from release {parent['version']}. DEV keeps its own working version."
            ru = f"Выпущена на основе релиза {parent['version']}. У рабочей копии DEV своя версия."
            if parent.get('separate_change'):
                en = f"Published from a separate Forge change based on release {parent['version']}. DEV keeps its own working version."
                ru = f"Выпущена из отдельного изменения Forge на основе релиза {parent['version']}. У рабочей копии DEV своя версия."
        row = _edition_row('public-stable', f"Public Stable {versions['stable']}", en, ru)
        row['release_digest'] = versions['digest']
        if parent:
            row['parent_release_digest'] = parent['release_digest']
        source = versions.get('stable_source') or {}
        if source.get('source_commit'):
            track = groups.get(source.get('track'))
            child = _edition_row('source', f"Forge · {source['source_commit'][:10]}",
                track['title'] if track else 'The original release did not record an approved track.',
                track['title_i18n']['values']['ru'] if track else 'В исходном релизе линия разработки не указана.')
            child.update(source_commit=source['source_commit'], change_ids=source['change_ids'])
            row['children'].append(child)
        public['children'].append(row)
    if beta := versions.get('public_beta'):
        row = _edition_row('public-beta', f"Public Beta {beta['version']}", 'Available for public testing.',
                          'Доступна для открытого тестирования.')
        row['release_digest'] = beta['release_digest']
        public['children'].append(row)
    for track, group in groups.items():
        count = (versions.get('tracks', {}).get(track) or {}).get('draft_count', 0)
        if count:
            group['subtitle'] = f"Tickets in the next draft: {count}"
            group['subtitle_i18n'] = {'values': {'en': group['subtitle'], 'ru': f'Задач в следующем черновике: {count}'}}
    result = [development, maintenance, public]
    if historical:
        history = _edition_group('history', 'Private Beta history', 'История Private Beta')
        history['children'] = historical
        result.append(history)
    return result + rows


def _edition_row(identity, title, english, russian):
    return {'id': f'edition-{identity}', 'kind': 'release_position', 'title': title,
            'subtitle': english, 'subtitle_i18n': {'values': {'en': english, 'ru': russian}},
            'children': []}


def _edition_group(identity, english, russian):
    return {'id': f'edition-{identity}', 'kind': 'release_track', 'title': english,
            'title_i18n': {'values': {'en': english, 'ru': russian}}, 'children': []}
