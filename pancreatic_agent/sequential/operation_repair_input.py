"""Build the same request-local repair projection for dispatch and audit."""

FIELD_REPAIR_PROMPT = (
    'Return one JSON object with {"set": {field: value}, "reconfirmed": [indices], '
    '"dependent_edits": [{"operation_index": index, "set": {field: value}}]}. '
    'Correct the listed fields using permitted evidence. For an exact quote, copy one short, '
    'unique, contiguous passage verbatim from the indicated citation. '
    'Re-evaluate and account for each listed dependent once. '
    'If an unlisted premise needs revision, return {"unisolated_target": target, "reason": explanation}.'
)

FIELD_REPAIR_WIRE = 'PDAC21_OPERATION_FIELD_REPAIR_V1'
QUOTE_REPAIR_WIRE = 'PDAC21_OPERATION_QUOTE_FIELD_REPAIR_V2'
PREMISE_REPAIR_WIRE = 'PDAC21_OPERATION_PREMISE_REPAIR_V2'
REFERENCE_REPAIR_WIRE = 'PDAC21_OPERATION_PREMISE_REPAIR_V3'
PREMISE_ERRORS = {'UNKNOWN_OR_WITHHELD_BELIEF_REFERENCE', 'UNKNOWN_OR_WITHHELD_EVIDENCE_REFERENCE'}
QUOTE_ERRORS = {'QUOTE_NOT_VERBATIM', 'QUOTE_OCCURRENCE_OUT_OF_RANGE'}
QUOTE_REPAIR_PROMPT = FIELD_REPAIR_PROMPT + (
    ' Each dependent has its own operation_index. If the corrected observation still supports a dependent, '
    'include its index in reconfirmed. If a change is needed, include that index and only the permitted edits '
    'in dependent_edits. Account for every listed index exactly once, including when all judgments still hold. '
    'A previous response outside the repair scope needs a revised response to the same observation and dependents.'
)
PREMISE_REPAIR_PROMPT = FIELD_REPAIR_PROMPT + (
    ' Replace the entire listed reference field, including its valid references. '
    'Evidence lists accept only applicable E observations. Belief dependencies accept only B judgments. '
    'A proposed ADD held for review is unavailable as a premise. Check the listed proposals and current '
    'visible objects. Use a replacement only if it supports the judgment as written. Use an empty belief '
    'dependency list only when the judgment needs no B premise. If an input judgment or observation needs '
    'revision first, identify its proposed target with unisolated_target. Return a nonempty set with the '
    'exact field name in fields. Account for any dependents by their listed indices.'
)
REFERENCE_REPAIR_PROMPT = FIELD_REPAIR_PROMPT + (
    ' Replace the entire named field of the rejected operation using the evidence observations (E) '
    'or the belief judgments (B), as indicated by required_premise. '
    'Remove references of a different kind and any unavailable references. The two kinds are not interchangeable. '
    'Keep valid references and select a replacement only if it supports the judgment as written. '
    'If the supplied observations do not support the judgment, identify the proposed premise needing revision '
    'with unisolated_target. Return the exact field name in fields. An empty belief dependency list means '
    'the judgment does not rely on a B premise. Previously rejected corrections require a changed response.'
)


def reference_repair_input(proposal, scope, error, context, retry_feedback):
    operations = proposal['operations']
    target = operations[scope['operation_index']]
    field = scope['fields'][0]
    container = target['changes'] if field.startswith('changes.') else target
    submitted = container.get(field.rsplit('.', 1)[-1], ()) or ()
    memory = context['previous_memory'] or {}
    previous_target = None
    kinds = {}
    premises = {}
    for component, group, key in (('E', 'evidence', 'model_evidence_id'), ('B', 'beliefs', 'belief_id'),
                                  ('U', 'uncertainties', 'uncertainty_id')):
        visible = {row[key]: row for row in memory.get(group, ()) if row.get('visibility') != 'WITHHELD'}
        kinds.update(dict.fromkeys(visible, component))
        if target['target'] in visible:
            previous_target = visible[target['target']]
        if component != 'U':
            premises[component] = {'in_memory': list(visible.values()), 'proposed': []}
    for op in operations:
        component = op['component']
        kinds[op['target']] = component
        if component in premises and op is not target and op['operation'] == 'ADD':
            premises[component]['proposed'].append(op)
    required = 'B' if error.code == 'UNKNOWN_OR_WITHHELD_BELIEF_REFERENCE' else 'E'
    body = {'operation': target, **scope, 'required_premise': required,
            'submitted_premises': {key: kinds.get(key, 'UNAVAILABLE') for key in submitted},
            'evidence_observations': premises['E'], 'belief_judgments': premises['B'],
            'dependents': [operations[i] for i in scope['dependent_indices']]}
    if previous_target is not None:
        body['prior_judgment_or_observation'] = previous_target
    if required == 'B':
        body['rejected_belief_premises'] = error.detail
    if retry_feedback:
        body['previous_repair_rejection'] = retry_feedback
    return body


def field_repair_input(proposal, scope, error, context, retrieved, *, focused, premise_repair=False):
    operations = proposal['operations']
    target = operations[scope['operation_index']]
    dependents = [operations[i] for i in scope['dependent_indices']]
    evidence = [op for op in operations if op['component'] == 'E']
    reason = error.code
    if focused and reason in QUOTE_ERRORS:
        alias = target['changes']['citation_id']
        citations = [row for row in context['permitted_citations'] if row['citation_id'] == alias]
        citations.extend(row for row in retrieved if row['citation_id'] == alias)
        return {'operation': target, 'reason': reason, **scope, 'dependents': dependents,
                'permitted_citations': [{key: row[key] for key in ('citation_id', 'exact_quote')}
                                        for row in citations]}
    body = {'operation': target, 'reason': reason, **scope, 'dependents': dependents,
            'evidence_proposals': evidence, 'permitted_context': context}
    if premise_repair:
        field = scope['fields'][0]
        prefix, _, name = field.rpartition('.')
        references = set((target['changes'] if prefix == 'changes' else target).get(name) or ())
        body['referenced_belief_proposals'] = [
            op for op in operations if op['component'] == 'B' and op['target'] in references]
        if reason == 'UNKNOWN_OR_WITHHELD_BELIEF_REFERENCE':
            body['premise_problems'] = error.detail
    if retrieved:
        body['retrieved_citations'] = retrieved
    return body


def quote_repair_input(proposal, scope, error, context, retrieved, retry_feedback):
    scoped = field_repair_input(proposal, scope, error, context, retrieved, focused=True)
    indices = scoped.pop('dependent_indices')
    fields = scoped.pop('dependent_editable_fields')
    scoped['dependents'] = [
        {'operation_index': index, 'operation': operation, 'editable_fields': fields[str(index)]}
        for index, operation in zip(indices, scoped['dependents'], strict=True)
    ]
    if retry_feedback:
        scoped['previous_repair_rejection'] = retry_feedback
    return scoped


def retrieved_quotes(history):
    return [{'citation_id': key, 'exact_quote': value.citation.exact_quote}
            for key, value in history.citations.items()] if history else []
