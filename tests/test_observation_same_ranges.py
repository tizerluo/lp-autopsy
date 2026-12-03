from copy import deepcopy
from dataclasses import replace
import subprocess
from types import MethodType

import pytest

from lpbot.observe.process import ObservationProcess
from observation_fakes import POOL,T0
from test_observation_process import process
from test_observation_widths import set_widths


def test_renamed_arms_annotate_status_and_weekly_from_frozen_widths(tmp_path):
    p,world,clock,_=process(tmp_path)
    set_widths(p,{'wide':.0005,'tight':.0001})
    world.metas[POOL]=replace(world.metas[POOL],tick_spacing=60)
    try:
        result=p.step()
        assert not result['errors']
        for row in result['episodes'][0]['books']:
            if row['arm']=='tight':assert row['same_range_as']=='wide'
            else:assert 'same_range_as' not in row
        assert '取整后与 wide 相同' in (p.dir/'status.md').read_text()
        assert '取整后与 wide 相同' in p.render(p.report(int(clock())))
    finally:p.close()


def test_many_arms_use_widest_matching_group_and_never_cross_scale_or_primary():
    books=[{'arm':arm,'scale':scale,'range':bounds} for scale in ('small','large')
           for arm,bounds in [('primary',[-10,10]),('wide',[-20,20]),('middle',[-10,10]),('tight',[-10,10]),('pending',None)]]
    # No corresponding primary or large-scale row may serve as this pending/single arm's match.
    books.append({'arm':'lone','scale':'small','range':[-30,30]})
    next(row for row in books if row['arm']=='wide' and row['scale']=='large')['range']=[-30,30]
    ObservationProcess._annotate_same_ranges(books,{'wide':.01,'middle':.005,'tight':.001,'pending':.0005,'lone':.0001})
    for row in books:
        if row['arm']=='tight':assert row['same_range_as']=='middle'
        elif row['arm'] in ('middle','lone'):assert row['same_range_as'] is None
        else:assert 'same_range_as' not in row
    tied=[{'arm':arm,'scale':'s','range':[-10,10]} for arm in ('z','a','narrow')]
    ObservationProcess._annotate_same_ranges(tied,{'z':.005,'a':.005,'narrow':.001})
    assert 'same_range_as' not in tied[1]
    assert tied[0]['same_range_as']==tied[2]['same_range_as']=='a'


@pytest.mark.parametrize('spacing,closed',[(1,False),(60,False),(60,True)])
def test_current_config_status_and_weekly_bytes_equal_independent_922793e(tmp_path,spacing,closed):
    import json
    NEW_BOOK_KEYS = ('hodl_50_50_pct', 'alpha_50_50_pct', 'liq_share', 'dilution_factor', 'dilution_adj_pnl_usd')
    def strip_new(raw: bytes) -> dict:
        data = json.loads(raw)
        for ep in data['episodes']:
            for bk in ep['books']:
                for k in NEW_BOOK_KEYS:
                    assert k in bk
                    bk.pop(k)
        return data
    namespace={'__name__':'observation_baseline'}
    try:
        src=subprocess.check_output(['git','show','922793e:src/lpbot/observe/process.py'],text=True,stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        pytest.skip("historical git baseline 922793e not present in clean open-source history")
    exec(src,namespace)
    baseline=namespace['ObservationProcess']
    p,world,clock,_=process(tmp_path)
    world.metas[POOL]=replace(world.metas[POOL],tick_spacing=spacing)
    try:
        identity=p.step()['episodes'][0]['id']
        if closed:
            engine=p.engine(identity);engine._exit_pool(engine.observation_pool,engine.now,'test_closed')
        p.last_step_seconds=.125
        p.write_status();p.report(int(clock()))
        json_names=['status.json',*[str(path.relative_to(p.dir)) for path in (p.dir/'weekly').iterdir() if path.suffix=='.json']]
        current={name:strip_new((p.dir/name).read_bytes()) for name in json_names}
        money=deepcopy(p.engine(identity).fingerprint())
        p._summary=MethodType(baseline._summary,p)
        p.write_status();p.report(int(clock()))
        assert current=={name:json.loads((p.dir/name).read_bytes()) for name in json_names}
        assert p.engine(identity).fingerprint()==money
    finally:p.close()
