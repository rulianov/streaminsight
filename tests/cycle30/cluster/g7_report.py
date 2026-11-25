import json, statistics, sys
rows=[json.loads(l) for l in open(sys.argv[1])]
data=[r for r in rows if 'phase' in r]
ids=['la','euronews','sports1','hbo']; ctrl=['tsn','SPORTS2']
def mean(v): return round(statistics.mean(v),2) if v else None
print('phases', {p:sum(1 for r in data if r['phase']==p) for p in ('base','rec','after')})
for k in ids+ctrl:
    for key in('cpu','age'):
        pass
    base=[r[k]['cpu'] for r in data if r['phase']=='base']; rec=[r[k]['cpu'] for r in data if r['phase']=='rec']; aft=[r[k]['cpu'] for r in data if r['phase']=='after']
    ages=[r[k]['age'] for r in data if r['phase']=='rec']
    d0=data[0][k]['drops']; d1=data[-1][k]['drops']
    print(k,'receiver cpu% base',mean(base),'rec',mean(rec),'after',mean(aft),'delta',round(mean(rec)-mean(base),2),'| max age rec',max(ages),'| drops',d0,'->',d1,'tdrops',data[0][k]['tdrops'],'->',data[-1][k]['tdrops'],'restarts',data[0][k]['restarts'],'->',data[-1][k]['restarts'],'reconn',data[0][k]['reconn'],'->',data[-1][k]['reconn'],'rss MB',round(data[0][k]['rss']/1e6),'->',round(max(r[k]['rss'] for r in data)/1e6))
    ages_all=sorted(ages); print('   age p99', ages_all[int(len(ages_all)*0.99)-1] if ages_all else None)
tops={p:{} for p in('base','rec','after')}
for r in data:
    if 'top' in r:
        for pod,m in r['top'].items(): tops[r['phase']].setdefault(pod,[]).append(m)
print('kubectl top (millicores, mean) pod: base/rec/after')
for pod in sorted(tops['base']):
    b,rc,a=[mean(tops[p].get(pod,[])) for p in('base','rec','after')]
    print(' ',pod[:32],b,rc,a, 'delta', round((rc or 0)-(b or 0)))
kv=[r['kv'] for r in data if 'kv' in r]; print('kv bytes max', {k:max(x[k] or 0 for x in kv) for k in ids})
fin=[r for r in rows if 'final' in r]
for k,v in fin[0]['final'].items(): print(k,v['bytes'],v['reason'],v['measured']['start_skew_ms'],v['measured']['stop_late_ms'],v['measured']['t_end'])
