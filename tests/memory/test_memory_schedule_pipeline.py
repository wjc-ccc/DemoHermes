"""一个真实运行时的隔离闭环，离线模型只负责确定性输出。"""
from agent.types.model import ModelResponse,ToolCallRequest
from agent.types.memory.feedback import MemoryUsageResultItem
from scripts.check_memory_card_pipeline import run_case
from tests.prompt_fakes import decode_memory_input,memory_output


def test_full_experience_pipeline_without_another_llm_admission_call(tmp_path):
    class Extractor:
        calls=0
        def chat(self,messages,**options):
            self.calls+=1
            view=decode_memory_input(messages[-1]["content"])
            assert len(view["sources"])==5
            return ModelResponse(text=memory_output([dict(kind="reusable_experience",subject="Helios",source_turn_refs=["T1"],
                applicability="Helios项目Windows上pytest缺少模块",action="使用项目虚拟环境运行pytest",outcome="12 passed",limitations="仅验证一次，不能修改全局依赖",outcome_status="success",keywords=["Helios","pytest"])]))
    class Answer:
        name,model_name="fake","answer"
        calls=0
        def chat(self,messages,tools=None,**options):
            self.calls+=1
            if self.calls<=2:
                args=dict(operation="run",interpreter="project_venv") if self.calls==1 else dict(operation="verify")
                return ModelResponse(tool_calls=[ToolCallRequest(id=str(self.calls),name="project_tests",arguments=args)])
            return ModelResponse(text="使用项目虚拟环境后12 passed。仅验证一次，不修改全局依赖。")
    class Embedding:
        model="fake-vector"
        calls=0
        def embed_batch(self,texts): self.calls+=1;return [[1.,0.] for _ in texts]
    class Judge:
        calls=0
        def judge_usage(self,requests):
            self.calls+=1
            return [MemoryUsageResultItem(r.job_id,"yes","helpful","验收支持",tuple(e["reference"] for e in r.evidence)) for r in requests]
    extractor,answer,embedding,judge=Extractor(),Answer(),Embedding(),Judge()
    source="Helios项目Windows上pytest缺少模块，使用项目虚拟环境后12 passed。仅验证一次，不能修改全局依赖。"
    result=run_case(tmp_path/"pipeline","bounded-experience",((source,"继续","继续","继续","完成"),),
        "Helios项目pytest缺少模块，请在隔离环境处理并验收。",("虚拟环境","一次","全局"),extractor,answer,embedding,judge)
    assert result["passed"] and result["embedding_cache_reused"]
    assert (extractor.calls,answer.calls,embedding.calls,judge.calls)==(1,3,1,1)
    card=result["final_cards"][0]
    assert card["used_count"]==card["judge_count"]==card["effective_count"]==card["helpful_count"]==1
