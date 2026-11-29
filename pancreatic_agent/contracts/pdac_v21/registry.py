from __future__ import annotations

from pydantic import BaseModel

from . import common, environment, experiments, memory_decision, review

MODEL_MODULES = (common, environment, memory_decision, review, experiments)


def contract_models() -> dict[str, type[BaseModel]]:
    models: dict[str, type[BaseModel]] = {}
    for module in MODEL_MODULES:
        for name in dir(module):
            value = getattr(module, name)
            if (isinstance(value, type) and issubclass(value, BaseModel)
                    and value.__module__ == module.__name__ and not name.startswith("_")):
                models[name] = value
    return dict(sorted(models.items()))


CONTRACT_MODELS = contract_models()
