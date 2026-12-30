"""Paired, isolated data-agent ablation. No DB access or changes to production prompts."""
import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter
from ablate import SAMPLES, sample
from panel import LLMClient, js


async def run(path):
    client = LLMClient.from_settings()
    assert client.is_configured and client.model == "deepseek-v4-pro"
    assert client.base_url.rstrip("/") in ("https://api.deepseek.com", "https://api.deepseek.com/v1")
    sdk = client.get_async_client()
    spent = 0.0
    try:
        with path.open("x", encoding="utf8") as file:
            for rep in range(1,4):
                for n in SAMPLES:
                    system, payload = await sample(n)
                    for show_question in ((True, False) if (n + rep) % 2 else (False, True)):
                        body = json.loads(payload)
                        if not show_question:
                            body.pop("question")
                        result = dict(n=n, rep=rep, raw_question=show_question)
                        start = perf_counter()
                        try:
                            response = await sdk.chat.completions.create(
                                model=client.model, messages=[dict(role="system",content=system),
                                    dict(role="user", content=js(body))],
                                temperature=0, max_tokens=1500, extra_body={"thinking":{"type":"disabled"}},
                                response_format={"type":"json_object"})
                            usage = response.usage
                            hit = getattr(usage, "prompt_cache_hit_tokens",0) or 0
                            spent += ((usage.prompt_tokens-hit)*9 + hit*.30 + usage.completion_tokens*27)/1e6
                            result.update(pin=usage.prompt_tokens, out=usage.completion_tokens, hit=hit,
                                plan=json.loads(response.choices[0].message.content))
                        except Exception as exc:
                            result.update(error=type(exc).__name__, http_status=getattr(exc,"status_code",None))
                        result.update(ms=round((perf_counter()-start)*1000))
                        file.write(js(result)+"\n")
                        file.flush()
                        if result.get("error") or spent >= 1:
                            print("Stopped", result.get("error"), result.get("http_status"), round(spent,3))
                            return
            print("30 isolated model calls", round(spent,3))
    finally:
        await sdk.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--online",action="store_true",required=True)
    parser.add_argument("--out",type=Path,required=True)
    asyncio.run(run(parser.parse_args().out))
