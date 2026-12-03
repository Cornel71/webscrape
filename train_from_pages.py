import hashlib
import json
import random
from pathlib import Path
from urllib.parse import urlparse

import ollama
import requests
from bs4 import BeautifulSoup
from datasets import load_dataset
from peft import LoraConfig
from trl import SFTConfig, SFTTrainer


PAGES = [
    "https://example.com/docs/page-one",
    "https://example.com/docs/page-two",
]

TEACHER_MODEL = "llama3.2"
BASE_MODEL = "Qwen/Qwen2.5-0.5B"
OUTPUT_DIR = "page-agent-adapter"

MAX_CHARS_PER_CHUNK = 1600
QUESTIONS_PER_CHUNK = 3


def fetch_page(url):
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS pages are allowed: {url}")

    response = requests.get(
        url,
        timeout=25,
        allow_redirects=False,
        headers={"User-Agent": "PageFineTuner/1.0"},
    )
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()

    text = " ".join(soup.get_text(" ").split())
    if not text:
        raise ValueError(f"No readable text found at {url}")
    return text


def split_into_chunks(text, size=MAX_CHARS_PER_CHUNK):
    chunks = []
    while text:
        if len(text) <= size:
            chunks.append(text)
            break

        cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size

        chunks.append(text[:cut].strip())
        text = text[cut:].strip()

    return [chunk for chunk in chunks if chunk]


def make_qa_examples(url, chunk):
    prompt = f"""
Create up to {QUESTIONS_PER_CHUNK} useful question-and-answer pairs
from the excerpt below.

Rules:
- Answers must be copied exactly from the excerpt.
- Do not use outside knowledge.
- Skip a question if the excerpt does not directly answer it.
- Return JSON only, in this format:
{{"qa":[{{"question":"...","answer":"..."}}]}}

Excerpt:
{chunk}
""".strip()

    result = ollama.generate(
        model=TEACHER_MODEL,
        prompt=prompt,
        format="json",
        options={"temperature": 0.1},
    )

    try:
        parsed = json.loads(result["response"])
        pairs = parsed.get("qa", [])
    except (json.JSONDecodeError, AttributeError):
        print(f"Skipping a chunk: couldn't parse generated JSON ({url})")
        return []

    examples = []
    for pair in pairs:
        question = str(pair.get("question", "")).strip()
        answer = str(pair.get("answer", "")).strip()
        if not question or not answer or answer not in chunk:
            continue

        examples.append({
            "prompt": (
                "Answer using only the source excerpt. "
                "If it doesn't contain the answer, say so.\n"
                f"Source URL: {url}\n"
                f"Excerpt: {chunk}\n"
                f"Question: {question}\n"
                "Answer:"
            ),
            "completion": answer,
        })

    return examples


def build_dataset():
    examples = []
    seen = set()

    for url in PAGES:
        print(f"Fetching {url}")
        text = fetch_page(url)

        for chunk in split_into_chunks(text):
            for example in make_qa_examples(url, chunk):
                key = (example["prompt"], example["completion"])
                if key not in seen:
                    seen.add(key)
                    examples.append(example)

    if len(examples) < 2:
        raise RuntimeError(
            f"Only {len(examples)} usable examples were generated. "
            "Add pages with more factual text or inspect the generation output."
        )
    random.Random(42).shuffle(examples)
    eval_count = max(1, round(len(examples) * 0.1))
    eval_examples = examples[:eval_count]
    train_examples = examples[eval_count:]

    if not train_examples:
        raise RuntimeError("Not enough examples to create a training set.")

    write_jsonl("train.jsonl", train_examples)
    write_jsonl("eval.jsonl", eval_examples)
    print(f"Created {len(train_examples)} training and "
          f"{len(eval_examples)} evaluation examples.")


def write_jsonl(filename, rows):
    with open(filename, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def fine_tune():
    train_data = load_dataset("json", data_files="train.jsonl", split="train")
    eval_data = load_dataset("json", data_files="eval.jsonl", split="train")

    trainer = SFTTrainer(
        model=BASE_MODEL,
        args=SFTConfig(
            output_dir=OUTPUT_DIR,
            num_train_epochs=1,
            per_device_train_batch_size=1,
            gradient_accumulation_steps=8,
            learning_rate=1e-4,
            completion_only_loss=True,
            eval_strategy="epoch",
            save_strategy="epoch",
            report_to="none",
        ),
        train_dataset=train_data,
        eval_dataset=eval_data,
        peft_config=LoraConfig(
            r=8,
            lora_alpha=16,
            lora_dropout=0.05,
            task_type="CAUSAL_LM",
        ),
    )

    trainer.train()
    trainer.save_model(OUTPUT_DIR)
    print(f"Fine-tuned adapter saved to: {Path(OUTPUT_DIR).resolve()}")


if __name__ == "__main__":
    build_dataset()
    fine_tune()
