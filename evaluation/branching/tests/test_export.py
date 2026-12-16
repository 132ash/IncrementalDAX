from evaluation.branching.analysis.export import candidates, evidence_rows


def test_public_checks_are_distinct_from_terminal_rewards():
    def row(kind, **payload):
        return dict(kind=kind, branch_id='g0-r1' if kind not in ('FORK', 'TERMINAL', 'VERIFY') else 'g0-r5',
                    payload=payload)
    winner, leaf = candidates('pdf-beam', [
        row('START'), row('SCORE', check_id='gulp', score=1), row('SCORE', check_id='api', score=0),
        row('SELECT'), row('FORK', checkpoint_id='g0-r1-1', parent_turn_id=1),
        row('TERMINAL', terminal_reason='stop'), row('VERIFY', task_reward=0)])
    assert winner['passed'] == 1 and winner['action'] == 'SELECT' and winner['reward'] is None
    assert leaf['depth'] == 2 and leaf['reward'] == 0 and leaf['passed'] is None


def test_export_only_fingerprints_private_commands():
    event = dict(event='e6', branch='g0-r1', turn=2, command='private data', feedback_id='a',
                 exit_code=1, artifact='extension', sha256=['b'])
    graph = dict(scenario='cython-bpo', qualified_cuts=['checkpoint'],
                 cuts=[dict(id='checkpoint', writer=event, readers=[dict(event, branch='g0-r2')],
                            shared_sha256=['b'])])
    emitted = list(evidence_rows(graph))
    assert 'private data' not in str(emitted)
    assert emitted[0]['command_sha256'] == emitted[1]['command_sha256']
    assert emitted[1]['exit_code'] == 1
