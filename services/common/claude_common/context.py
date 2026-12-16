"""Context-window management: fit a conversation into one llama-server slot.

A slot holds ctx_per_slot tokens (--ctx-size / --parallel), prompt AND answer
together. Budget for the prompt:

    budget = ctx_per_slot - max_tokens - margin

The system prompt is always kept. Then the newest messages are added while they
fit; older ones are dropped (and the UI is told how many). A single new message
that cannot fit even alone is a 413, because trimming history cannot fix it.

Per-message counts come from the database (exact, measured when the message was
written: /tokenize for user text, usage.completion_tokens for answers). Each
message also costs TEMPLATE_OVERHEAD tokens for the chat-template markers
(<|im_start|>role\\n ... <|im_end|>\\n).
"""
from dataclasses import dataclass
from typing import List

TEMPLATE_OVERHEAD = 5
GENERATION_PROMPT = 4      # "<|im_start|>assistant\n" + empty think block
DEFAULT_MARGIN = 128


class PromptTooLarge(Exception):
    def __init__(self, needed: int, budget: int):
        super().__init__("message needs {} tokens, budget is {}".format(needed, budget))
        self.needed = needed
        self.budget = budget


@dataclass
class ContextPlan:
    messages: List[dict]
    prompt_tokens: int
    dropped: int
    budget: int


def history_budget(ctx_per_slot: int, max_tokens: int, prompt_cap: int = 0, margin: int = DEFAULT_MARGIN) -> int:
    """Prompt tokens one request may carry: the slot minus the answer and a margin, optionally
    capped. The cap exists for slow prefill (AWS Graviton3 reads ~80 tok/s, so 3,456 uncached
    tokens are ~45 s before the first token); the summarizer covers what falls out."""
    budget = ctx_per_slot - max_tokens - margin
    return min(budget, prompt_cap) if prompt_cap and prompt_cap > 0 else budget


def plan_context(system_prompt: str, system_tokens: int, history: List[dict], new_message: dict,
                 new_tokens: int, max_tokens: int, ctx_per_slot: int, margin: int = DEFAULT_MARGIN,
                 prompt_cap: int = 0) -> ContextPlan:
    """history: oldest-first dicts with role, content, tokens. Returns what to send."""
    budget = history_budget(ctx_per_slot, max_tokens, prompt_cap, margin)
    fixed = system_tokens + TEMPLATE_OVERHEAD + GENERATION_PROMPT
    need_new = new_tokens + TEMPLATE_OVERHEAD
    if fixed + need_new > budget:
        raise PromptTooLarge(fixed + need_new, budget)

    used = fixed + need_new
    kept = []
    for msg in reversed(history):
        cost = int(msg.get("tokens") or 0) + TEMPLATE_OVERHEAD
        if used + cost > budget:
            break
        kept.append(msg)
        used += cost
    kept.reverse()
    # never start the window with an orphan assistant reply
    while kept and kept[0]["role"] == "assistant":
        used -= int(kept[0].get("tokens") or 0) + TEMPLATE_OVERHEAD
        kept.pop(0)

    messages = [{"role": "system", "content": system_prompt}]
    messages += [{"role": m["role"], "content": m["content"]} for m in kept]
    messages.append({"role": new_message["role"], "content": new_message["content"]})
    return ContextPlan(messages=messages, prompt_tokens=used, dropped=len(history) - len(kept), budget=budget)


def context_usage(system_tokens: int, history: List[dict], max_tokens: int, ctx_per_slot: int,
                  margin: int = DEFAULT_MARGIN, older: bool = False, prompt_cap: int = 0) -> dict:
    """How full a chat's context window is, for the UI meter. Same arithmetic as
    plan_context, for the next (still empty) user message:
      used     tokens the next prompt would carry (system + the history that still fits)
      total    tokens of the whole conversation (more than `budget` = older turns dropped)
      budget   prompt budget = ctx_per_slot - max_tokens - margin"""
    budget = history_budget(ctx_per_slot, max_tokens, prompt_cap, margin)
    fixed = system_tokens + TEMPLATE_OVERHEAD + GENERATION_PROMPT + TEMPLATE_OVERHEAD
    total = fixed + sum(int(m.get("tokens") or 0) + TEMPLATE_OVERHEAD for m in history)
    plan = plan_context("", system_tokens, history, {"role": "user", "content": ""}, 0, max_tokens,
                        ctx_per_slot, margin, prompt_cap)
    # older: the chat has earlier messages than the ones read (only the newest window is read)
    return {"used": plan.prompt_tokens, "total": total, "budget": budget, "ctx_per_slot": ctx_per_slot,
            "max_tokens": max_tokens, "dropped": plan.dropped, "older": older}


PROJECT_HEADER = ("\n\nProject instructions. The user wrote these for every chat in this project; "
                  "follow them unless they conflict with the rules above:\n")


SUMMARY_HEADER = ("\n\nSummary of the earlier part of this conversation (written automatically, it may be "
                  "incomplete; the newest messages follow in full):\n")


def summary_block(summary: str) -> str:
    summary = (summary or "").strip()
    return SUMMARY_HEADER + summary if summary else ""


def project_block(instructions: str) -> str:
    """What a project adds to the system prompt (its tokens are counted once, when saved)."""
    instructions = (instructions or "").strip()
    return PROJECT_HEADER + instructions if instructions else ""


def clamp_max_tokens(requested, default: int, cap: int) -> int:
    if not requested:
        return default
    return max(1, min(int(requested), cap))
