def structured_call_options(model):
    from agent.types.model import ModelConfig
    config = getattr(model, "config", None) or ModelConfig()
    if not config.disable_structured_thinking or not str(getattr(model,"model_name","")).startswith(config.structured_model_prefixes):
        return {}
    provider=getattr(model,"name","")
    if provider in {"claude", "doubao"}:
        return {"thinking":{"type":"disabled"}}
    if provider=="deepseek":
        return {"extra_body":{"thinking":{"type":"disabled"}}}
    return {}
