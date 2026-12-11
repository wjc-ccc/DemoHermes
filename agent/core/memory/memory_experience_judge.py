"""用有界证据和 System One 问答独立评判经验采纳与结果。

不改变上下文准入判官协议；标签只表示可观察采纳和结果，不证明因果增益。
"""
from __future__ import annotations

from agent.types.memory.experience_judge import MemoryExperienceJudgeConfig
from agent.types.memory.claim_evidence import MemoryEvidenceConfig
import hashlib
import json
import math
import time
from typing import Any, Mapping, Sequence

import httpx

from agent.types.memory.experience import MemoryExperienceConfig
from agent.types.perception.judge import JudgeConfig
from .memory_claim_evidence import substantive_outcome
from agent.types.memory.feedback import MemoryUsageRequestItem, MemoryUsageResultItem


class ExperienceJudgeError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)




class SystemOneExperienceJudge:
    """单次最多八题；每张卡的使用评价占两题。"""
    supports_call_trace = True

    def __init__(self, *, api_key: str, base_url: str, model: str,
                 timeout: float = JudgeConfig().timeout_seconds, batch_size: int = MemoryExperienceConfig().judge_batch_size,
                 min_probability: float = MemoryExperienceConfig().judge_min_probability,
                 client: httpx.Client | None = None, rules_config=None, evidence_config=None):
        if not api_key or not base_url or not model:
            raise ValueError("Experience judge requires api_key, base_url and model")
        if not 0 < min_probability <= 1 or timeout <= 0:
            raise ValueError("Invalid experience judge limits")
        self.rules_config = rules_config or MemoryExperienceJudgeConfig()
        self.evidence_config = evidence_config or MemoryEvidenceConfig()
        self._api_key, self._base_url, self._model = api_key, base_url.rstrip("/"), model
        self._timeout = timeout
        self._batch_size = max(1, min(int(batch_size), 4))
        self._min_probability = min_probability
        self._client = client
        signature = json.dumps({"endpoint": self._base_url, "model": model, "rules": self.rules_config.guidance,
                                "outcome_guard": "substantive-outcome-v1",
                                "adoption": self.rules_config.adoption, "effect": self.rules_config.effect,
                                "min_probability": min_probability, "batch_size": self._batch_size}, sort_keys=True)
        digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]
        self.id = f"experience-systemone:{httpx.URL(self._base_url).host}:{model}:v1:{digest}"

    @property
    def is_usable(self) -> bool:
        return True

    def judge_usage(self, requests: Sequence[MemoryUsageRequestItem], *, on_call=None) -> list[MemoryUsageResultItem]:
        results: list[MemoryUsageResultItem] = []
        for start in range(0, len(requests), self._batch_size):
            batch = requests[start:start + self._batch_size]
            state: dict[str, Any] = {"rules": self.rules_config.guidance}
            questions = {}
            for index, request in enumerate(batch, 1):
                state[f"i{index}"] = {
                    "goal": request.goal, "target_model": request.model_key,
                    "card": card_view(request.card),
                    "before_exposure": request.before_evidence,
                    "after_exposure": request.evidence,
                    "evidence_complete": request.evidence_complete,
                }
                questions[f"a{index}"] = {"type": "choice", "criteria": self.rules_config.adoption,
                    "instructions": f"Did after_exposure in i{index} observably implement this card?"}
                questions[f"e{index}"] = {"type": "choice", "criteria": self.rules_config.effect,
                    "instructions": f"What observed effect followed adopting the suggestion in i{index}?"}
            body = self._ask(state, questions, on_call=on_call, job_ids=tuple(request.job_id for request in batch))
            answers = body.get("answers")
            if not isinstance(answers, dict):
                raise ExperienceJudgeError("invalid_response")
            for index, request in enumerate(batch, 1):
                adopted, _ = self._choice(_answer(answers, f"a{index}", f"i{index}"), self.rules_config.adoption)
                effect, _ = self._choice(_answer(answers, f"e{index}", f"i{index}"), self.rules_config.effect)
                adopted = adopted or "unknown"
                effect = effect or "unknown"
                actions = tuple(e for e in request.evidence if e.get("kind") in {"action", "answer"})
                outcomes = tuple(e for e in request.evidence if e.get("kind") == "outcome"
                                 and substantive_outcome(str(e.get("text") or ""), config=self.evidence_config))
                if not actions:
                    adopted = "unknown"
                if adopted != "yes" or not outcomes or not request.evidence_complete:
                    effect = "unknown"
                refs = tuple(dict.fromkeys(str(e["reference"]) for e in request.evidence
                                           if isinstance(e.get("reference"), str)))
                results.append(MemoryUsageResultItem(request.job_id, adopted, effect,
                    "observational_judgment" if adopted != "unknown" else "insufficient_observable_evidence", refs))
        return results


    def _choice(self, answer: Any, choices: Mapping[str, str]) -> tuple[str | None, float | None]:
        if not isinstance(answer, dict) or answer.get("choice") not in choices:
            return None, None
        choice = answer["choice"]
        probabilities = answer.get("probabilities")
        if probabilities is None:
            return choice, None
        probability = probabilities.get(choice) if isinstance(probabilities, dict) else None
        if (isinstance(probability, bool) or not isinstance(probability, (int, float))
                or not math.isfinite(probability) or not self._min_probability <= probability <= 1):
            return None, None
        return choice, float(probability)

    def _ask(self, state: dict, questions: dict, *, on_call=None, job_ids=()) -> dict:
        from agent.types.perception.trace import ModelCallSnapshot
        started, timer = time.time(), time.perf_counter()
        body, error = None, None
        failed_usage = None
        try:
            body = self._post(state, questions)
            return body
        except Exception as exc:
            error = str(exc)
            failed_usage = getattr(exc, "usage", None)
            raise
        finally:
            if on_call is not None:
                on_call(ModelCallSnapshot(attempt=1, purpose="memory_reflection", provider="systemone",
                    model=self._model, served_model=body.get("model") if isinstance(body, dict) and isinstance(body.get("model"), str) else None,
                    started_at=started, finished_at=time.time(), duration_ms=max(0, int((time.perf_counter() - timer) * 1000)),
                    error=error, usage=body.get("usage") if isinstance(body, dict) and isinstance(body.get("usage"), dict)
                        else failed_usage if isinstance(failed_usage,dict) else {}), job_ids)

    def _post(self, state: dict, questions: dict) -> dict:
        if len(questions) > 8:
            raise ExperienceJudgeError("too_many_questions")
        payload = {"model": self._model, "state": state, "questions": questions}
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        try:
            post = self._client.post if self._client is not None else httpx.post
            response = post(self._base_url, json=payload, headers=headers, timeout=self._timeout)
        except httpx.TimeoutException as exc:
            raise ExperienceJudgeError("timeout") from exc
        except httpx.HTTPError as exc:
            raise ExperienceJudgeError("unreachable") from exc
        if response.status_code >= 400:
            failure = ExperienceJudgeError(f"http_{response.status_code}")
            try:
                payload = response.json()
                failure.usage = payload.get("usage") if isinstance(payload,dict) else None
            except (ValueError,TypeError):
                pass
            raise failure
        try:
            body = response.json()
        except (TypeError, ValueError) as exc:
            raise ExperienceJudgeError("invalid_response") from exc
        if not isinstance(body, dict):
            raise ExperienceJudgeError("invalid_response")
        return body


def _answer(answers: Mapping[str, Any], key: str, item: str) -> Any:
    candidates = [answers[key]] if key in answers else []
    nested = answers.get(item)
    if isinstance(nested, dict) and key in nested:
        candidates.append(nested[key])
    return candidates[0] if candidates and all(v == candidates[0] for v in candidates) else None


def _mapping(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else value.model_dump(mode="json")


def card_view(card: Any) -> dict:
    item = _mapping(card)
    fields = ('item_id','card_id','revision','content','payload','scope_key')
    return {key: item[key] for key in fields if item.get(key) is not None}
