"""Budget contract for opt-in, local hierarchical summarization.

A tokenizer/count callable should be supplied by an adapter for exact counts.
A conservative UTF-8 bound is the explicit fallback, never described as an
exact model tokenization. Prompt+history+output reserves share one num_ctx.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class BudgetResult:
    text: str
    token_count: int
    max_input_tokens: int
    count_kind: str
    truncated: bool


class ModelContextBudget:
    def __init__(self, *, num_ctx: int, num_predict: int = 340,
                 safety_tokens: int = 128,
                 token_counter: Callable[[str], int] | None = None):
        if type(num_ctx) is not int or num_ctx < 256:
            raise ValueError("num_ctx must be >=256")
        if (type(num_predict) is not int or type(safety_tokens) is not int or
                num_predict < 1 or safety_tokens < 0 or
                num_predict+safety_tokens >= num_ctx):
            raise ValueError("Invalid output or safety reserve")
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.safety_tokens = safety_tokens
        self.token_counter = token_counter

    @property
    def kind(self) -> str:
        return "model-tokenizer" if self.token_counter else "conservative-utf8-bound"

    def tokens(self, text: str) -> int:
        if not isinstance(text,str):
            raise TypeError("Input must be text")
        # Not guaranteed exact for every model. Upper-bound heuristic of
        # 1 potential token per UTF-8 byte, including multibyte source.
        n = self.token_counter(text) if self.token_counter else len(text.encode("utf-8"))
        if type(n) is not int or n < 0:
            raise ValueError("Tokenizer returned an invalid count")
        return n

    def fit(self, source: str, *, instruction: str = "", history: str = "",
            suffix: str = "", min_source_tokens: int = 1) -> BudgetResult:
        overhead = self.tokens(instruction) + self.tokens(history) + self.tokens(suffix)
        maximum = self.num_ctx - self.num_predict - self.safety_tokens - overhead
        if maximum < min_source_tokens:
            raise ValueError("Prompt overhead consumes model context budget")
        actual = self.tokens(source)
        if actual <= maximum:
            return BudgetResult(source,actual,maximum,self.kind,False)
        # Cut by complete source lines to avoid masking line-number provenance.
        # Do not overwrite the original persistent summary.
        chosen=[]
        for line in source.splitlines(keepends=True):
            candidate="".join(chosen)+line
            if self.tokens(candidate)>maximum:
                break
            chosen.append(line)
        bounded="".join(chosen)
        return BudgetResult(bounded,self.tokens(bounded),maximum,self.kind,True)

    def safe_call(self, llm, *, system: str, user: str,
                  history: str = "", source: str):
        fitted = self.fit(source,instruction=system+"\n"+user+"\n",
                          history=history)
        if not fitted.text:
            raise ValueError("No complete source line fits in model context")
        prompt=user+"\n"+fitted.text
        response=llm.call([{"role":"system","content":system},
                           {"role":"user","content":prompt}],
                          tools=False,num_predict=self.num_predict)
        return response,fitted
