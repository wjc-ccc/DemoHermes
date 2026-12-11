from jsonschema import Draft202012Validator
from agent.types.action.execution import GateDecision


class PostGuard:
    def __init__(self, catalog):
        self.catalog = catalog

    def check(self, name, result, context):
        entry = self.catalog.get(name)
        if self.catalog.contract_hash(name) != context.contract_hashes.get(name):
            return GateDecision(verdict="block", layer="post", reasons=("contract_drift",))
        output = result.model_dump(mode="json")
        schema = entry.action_contract.output_schema
        if result.ok and schema is not None:
            errors = list(Draft202012Validator(schema).iter_errors({key: value for key, value in result.output.items() if key != "text"}))
            if errors:
                return GateDecision(verdict="block", layer="post", reasons=("invalid_output",))
        for guard in entry.action_contract.post_guards:
            decision = guard(result, context)
            if decision.verdict != "accept":
                return decision
            if decision.effective_value is not None:
                output = decision.effective_value
        return GateDecision(verdict="accept", layer="post", effective_value=output)

