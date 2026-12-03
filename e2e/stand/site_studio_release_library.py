"""Native Site Studio controls for immutable versions and explicit domains."""
from copy import deepcopy


def repair_release_library(page,app,query,command,update):
    state=page.setdefault('initialState',{})
    state.update(release_library={'available':False,'items':[],'domains':[],'has_domains':False},release_library_offset=0,
        selected_release_context={},release_target_context={},selected_release_id='',release_target_hostname='')
    widgets={w['id']:w for w in page['widgets']}
    if 'publication_commands' not in widgets:return
    visible="$state.authoring_tool === 'publication'"
    isolated="$state.release_library.available === true && $state.release_library.has_domains === true"
    initial_publication="$state.release_library.available === true && $state.release_library.has_domains === false"
    refresh=lambda on:command(on,'query_prepared_releases',params={'offset':'$state.release_library_offset'},resultStateKey='release_library',errorStateKey='publication_error',invalidates=['site-studio:release-library'])
    for action in widgets.get('authoring_tools',{}).get('actions',[]):
        if action.get('on')=='click:publication':action.setdefault('followups',[]).append(refresh('click:publication'))
    for identifier in ['publication_commands','publication_plan','component_upgrade_commands']:
        if identifier in widgets:
            old=widgets[identifier].get('visibleIf',visible)
            widgets[identifier]['visibleIf']=f'({old}) && ({initial_publication})'
    summary={'id':'release_library_summary','type':'item.details','area':'authoring','visibleIf':visible,
        'dataSource':{'kind':'static','value':{'title':'Версии и публикация','description':'$state.release_library.availability_text'}},
        'inputs':{'titleKey':'title','fields':[{'id':'description','label':'Порядок работы'}]}}
    versions={'id':'prepared_release_versions','type':'ui.list','area':'authoring','title':'Подготовленные версии',
        'visibleIf':visible+" && $state.release_library.available === true",
        'dataSource':{'kind':'static','value':'$state.release_library.items'},
        'inputs':{'itemIdKey':'release_id','titleKey':'title','subtitleKey':'prepared_at_text','selectedStateKey':'selected_release_id',
            'emptyText':'Подготовленных версий пока нет. Сохраните текущий черновик как новую версию.',
            'meta':[{'key':'revision_id','label':'Черновик','kind':'text'},{'key':'domains_text','label':'Опубликована','kind':'text'}]},
        'actions':[update('select',selected_release_id='$event.release_id',selected_release_context='$event')]}
    targets={'id':'release_publication_targets','type':'ui.list','area':'authoring','title':'Домен публикации',
        'visibleIf':visible+' && ('+isolated+')','dataSource':{'kind':'static','value':'$state.release_library.domains'},
        'inputs':{'itemIdKey':'hostname','titleKey':'hostname','subtitleKey':'version_text','selectedStateKey':'release_target_hostname',
            'meta':[{'key':'published_at_text','label':'Опубликована','kind':'text'},{'key':'prepared_at_text','label':'Подготовлена','kind':'text'}]},
        'actions':[update('select',release_target_hostname='$event.hostname',release_target_context='$event')]}
    selected={'id':'release_publication_selection','type':'item.details','area':'authoring','visibleIf':visible+' && ('+isolated+')',
        'dataSource':{'kind':'static','value':{'title':'Выбрано для публикации','version':'$state.selected_release_context.title',
            'prepared':'$state.selected_release_context.prepared_at_text','domain':'$state.release_target_hostname'}},
        'inputs':{'titleKey':'title','fields':[{'id':'version','label':'Версия'},{'id':'prepared','label':'Подготовлена'},{'id':'domain','label':'Домен'}]}}
    retain=command('click:retain-release','prepare_site_release',params={
        'expected_revision_id':'$state.publication_context.item.active_revision_id',
        'expected_source_digest':'$state.publication_context.item.active_source_digest'},
        resultStateKey='prepared_release_result',errorStateKey='publication_error',timeoutMs=600000,invalidates=['site-studio:release-library'],
        followups=[refresh('click:retain-release'),update('click:retain-release',publication_pending=False,
            selected_release_id='$state.prepared_release_result.release.release_id',
            selected_release_context='$state.prepared_release_result.release',
            publication_task={'id':'site-release','label':'Подготовка версии','status':'completed','message':'Версия сохранена. Действующие домены не изменены.'})])
    observe=command('click:retain-release','query_publication',resultStateKey='publication_context',errorStateKey='publication_error',invalidates=[],followups=[retain])
    prepare=update('click:retain-release',publication_pending=True,publication_feedback_visible=True,publication_error={},
        publication_task={'id':'site-release','label':'Подготовка версии','status':'running','message':'Сохраняем неизменяемый снимок черновика.'})
    prepare['followups']=[observe]
    publish=command('click:assign-release','publish_prepared_release',params={
        'release_id':'$state.release_publish_request.release_id','hostname':'$state.release_publish_request.hostname',
        'expected_assignment_digest':'$state.release_publish_request.assignment_digest','confirmed':True},
        resultStateKey='release_publication_result',errorStateKey='publication_error',timeoutMs=600000,invalidates=['site-studio:release-library'],
        followups=[refresh('click:assign-release'),update('click:assign-release',publication_pending=False,
            release_target_context={},release_target_hostname='',publication_task={'id':'site-release','label':'Публикация версии',
                'status':'completed','message':'Выбранный домен обновлён. Другие домены сохранили свои версии.'})])
    assign=update('click:assign-release',publication_pending=True,publication_feedback_visible=True,publication_error={},
        release_publish_request={'release_id':'$state.selected_release_id','hostname':'$state.release_target_hostname',
                                 'assignment_digest':'$state.release_target_context.assignment_digest'},
        publication_task={'id':'site-release','label':'Публикация версии','status':'running','message':'Переключаем только выбранный домен.'})
    assign.update(confirmation={'message':'Опубликовать $state.selected_release_context.title на $state.release_target_hostname? Остальные домены сохранят свои версии.',
                                'confirmLabel':'Опубликовать на $state.release_target_hostname'},followups=[publish])
    controls={'id':'release_library_commands','type':'ui.actions','area':'authoring','visibleIf':visible,
        'inputs':{'variant':'autoOverflow','singleLine':True,'buttons':[
            {'id':'refresh-releases','label':'Обновить','title':'Обновить список подготовленных версий'},
            {'id':'retain-release','label':'Подготовить','title':'Сохранить текущий черновик как новую версию','enabledIf':'$state.release_library.available === true && $state.publication_pending !== true'},
            {'id':'assign-release','label':'Опубликовать','title':'Опубликовать выбранную версию на выбранном домене','enabledIf':"$state.release_library.can_publish === true && $state.selected_release_id !== '' && $state.release_target_hostname !== '' && $state.publication_pending !== true && $state.release_target_context.publication_pending !== true"},
            {'id':'earlier-releases','label':'Ранее','visibleIf':'$state.release_library.has_next === true'},
            {'id':'newer-releases','label':'Новее','visibleIf':'$state.release_library.has_previous === true'}]},
        'actions':[refresh('click:refresh-releases'),prepare,assign]}
    at=page['widgets'].index(widgets['publication_commands'])
    for on,offset in [('click:earlier-releases','$state.release_library.next_offset'),('click:newer-releases','$state.release_library.previous_offset')]:
        move=update(on,release_library_offset=offset);move['followups']=[refresh(on)];controls['actions'].append(move)
    page['widgets'][at:at]=[summary,controls,versions,targets,selected]
    # A project switch cannot carry a selection or approval to another site.
    from site_studio_workbench import walk
    for action in walk(page):
        if action.get('type')=='updateState' and 'site_project_id' in action.get('params',{}):
            action['params'].update(selected_release_id='',selected_release_context={},release_target_hostname='',release_target_context={},
                                   release_library={'available':False,'items':[],'domains':[],'has_domains':False},release_library_offset=0)
