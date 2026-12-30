from copy import deepcopy
import pytest
from adaos.services.site_studio import compile_site_revision
from adaos.services.site_studio.contracts import SiteStudioContractError
from test_site_studio_authoring import _source, CREATED

def dashboard_source():
    source=_source('compact-dashboard',CREATED)
    data={'title':'Cities','rows':[{'id':'one','name':'City','confidence':'low','history':[0,None,150]}],
          'idField':'id','labelField':'name','searchFields':['name'],
          'columns':[{'field':'name','label':'Name','sortField':'name','prefix':{'field':'confidence','mapping':{
              'low':{'symbol':'●','label':'Low confidence','title':'District context; city needs review','tone':'attention'}}}}],
          'series':[{'field':'history','label':'Population','unit':'people','periods':[{'label':'2023','source':'A'},
              {'label':'2024','source':'A'},{'label':'2025','source':'B','breakBefore':True}]}]}
    source['resources'].append({'id':'cities','type':'site.dashboard','public':True,'data':data})
    source['routes'][0]['sections'].append({'id':'cities','component':'site.dashboard','resource_ref':'cities'})
    return source,data

def test_compact_indicators_and_dated_series_preserve_numeric_source_and_missingness():
    source,data=dashboard_source();original=deepcopy(source)
    result=compile_site_revision(source)
    projected=next(w['inputs']['data'] for w in result['preview']['page']['widgets'] if w['id']=='cities')
    assert source==original and projected['rows']==data['rows']
    assert projected['columns']==data['columns'] and projected['series']==data['series']

def test_repeatable_detail_records_and_row_provenance_are_typed_and_retained():
    source,data=dashboard_source()
    data['rows'][0].update(events=[{'title':'First rename','act':'A'},{'title':'Second rename','act':'B'}],citation='Rosstat row 42',scope='city')
    data['detailColumns']=[{'field':'history','label':'History','sourceField':'citation','coverageField':'scope'}]
    data['detailCollections']=[{'field':'events','label':'Name history','titleField':'title','columns':[{'field':'act','label':'Act'}]}]
    data['map']={'publicKey':'','latitudeField':'lat','longitudeField':'lon','showLegend':False}
    result=compile_site_revision(source)
    projected=next(w['inputs']['data'] for w in result['preview']['page']['widgets'] if w['id']=='cities')
    assert projected['detailCollections']==data['detailCollections']
    assert projected['rows'][0]['events']==data['rows'][0]['events']
    assert projected['detailColumns'][0]['sourceField']=='citation'
    assert projected['map']['showLegend'] is False

@pytest.mark.parametrize('bad',[{'tone':'url(evil)'},{'symbol':'<script>alert(1)</script>'},{'css':'color:red'}])
def test_indicator_contract_cannot_expand_into_arbitrary_styles_or_code(bad):
    source,data=dashboard_source();data['columns'][0]['prefix']['mapping']['low'].update(bad)
    with pytest.raises(SiteStudioContractError):compile_site_revision(source)
