"""Matched full replay of S0 and the unchanged 1428 candidate, without fact cap."""
import copy
import hashlib
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from v3_clinical_round import OUT, BASE, DATA, load, write, digest, API, probe, judge_one
from pdac_rsi_code import SOURCE_HASH
from pdac_rsi_code.actor import Runner
from pdac_rsi_code.evolution import Registry

NEW = OUT / 'revision7_output6400'
VERSIONS = ['1f0a4f6ce4614800', '1428ed405c3edb15']


def main():
    registry = Registry(OUT / 'registry')
    manifest = {
        'runtime_revision': 7, 'runtime_code_hash': SOURCE_HASH,
        'driver_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'versions': VERSIONS, 'patients': ['PDAC07', 'PDAC10', 'PDAC08'],
        'change': 'User requested removing legacy max_facts=18; fact list has no count limit.',
        'output_budget_reason': 'Both variants truncated after removing fact-count cap; increase serialization budget equally, not RSI.',
        'memory_bytes': 6500, 'input_bytes': 28000, 'output_tokens': 6400,
        'same_common_harness_for_parent_and_candidate': True,
        'candidate_text_unchanged': True, 'new_proposals': 0,
        'full_replay_from_first_event': True, 'cross_revision_resume': False,
        'clinical_criteria': 'Existing frozen V3 criteria; independent gpt-6.1-sol.',
        'no_automatic_promotion': True,
    }
    pin = NEW / 'manifest.json'
    if pin.exists() and load(pin) != manifest:
        raise ValueError('revision7 plan changed')
    write(pin, manifest)

    def run(pid, version):
        result_path = NEW / 'results' / f'{pid}_{version}.json'
        if result_path.exists():
            # A failed actor is preserved too; no opportunistic restart.
            return load(result_path)
        result = Runner(DATA, NEW, API(BASE.parent / 'IPMN/.env', NEW / 'actor_cache', output_tokens=6400), registry).run(
            pid, pid + '_' + version, version, task='A')
        result = {'patient': pid, 'version': version, **result}
        write(result_path, result)
        return result

    with ThreadPoolExecutor(max_workers=4) as executor:
        for f in as_completed([executor.submit(run, pid, version)
                for pid in ['PDAC07', 'PDAC10', 'PDAC08'] for version in VERSIONS]):
            print(f.result(), flush=True)

    units = [u for u in load(OUT / 'units.json') if u['task'] == 'CLINICAL_RETRIEVAL']
    guard = load(OUT / 'regression08_manifest.json')
    units.append({'unit_id': 'REGRESSION_PDAC08_INITIAL', 'patient': 'PDAC08',
                  'time': guard['action_common_time'], 'criteria': guard['criteria']})
    jobs = []
    for unit in units:
        for version in VERSIONS:
            pid = unit['patient']
            result = load(NEW / 'results' / f'{pid}_{version}.json')
            if not result['complete']:
                continue
            root = NEW / 'runs' / (pid + '_' + version) / pid
            commits = [load(p) for p in sorted((root / 'commits').glob('*.json'))]
            current = next(c for c in commits if c['time'] == unit['time'])
            bundle = copy.deepcopy(registry.bundle(version))
            bundle['memory'].pop('max_facts', None)
            answer = probe(unit, version, {'version': version, 'memory': current['memory']}, bundle,
                           output=NEW / 'clinical_answers' / f'{pid}_{version}.json')
            for original in unit['criteria']:
                criterion = original if pid == 'PDAC08' else load(OUT / 'validated_screen' /
                    f"{unit['unit_id']}_parent_{original['criterion_id']}.json")['criterion']
                jobs.append((unit, version, answer['answer'], criterion,
                             'revision7_output6400/clinical_grades'))
            if pid == 'PDAC08':
                cp_unit = next(u for u in load(OUT / 'units.json') if u['unit_id'] == 'CP08_INITIAL')
                def project(c):
                    return {'time': c['time'], 'decision': {k: c['decision'][k]
                            for k in ['is_checkpoint', 'reason', 'evidence_ids']}}
                cp = {'prior_checkpoints': [project(c) for c in commits
                      if c['time'] < unit['time'] and c['decision']['is_checkpoint']],
                      'decision_on_D018': project(current)}
                write(NEW / 'cp_answers' / f'{pid}_{version}.json', cp)
                for original in cp_unit['criteria']:
                    criterion = load(OUT / 'validated_screen' /
                        f"CP08_INITIAL_parent_{original['criterion_id']}.json")['criterion']
                    jobs.append((cp_unit, version, cp, criterion,
                                 'revision7_output6400/cp_grades'))
    with ThreadPoolExecutor(max_workers=2) as executor:
        for f in as_completed([executor.submit(judge_one, *job) for job in jobs]):
            f.result()
    write(NEW / 'finished.json', {'actor_runs': 6, 'atomic_judgements': len(jobs),
                                'runtime_code_hash': SOURCE_HASH, 'active_version': registry.active()})


if __name__ == '__main__':
    main()
