"""Real LoRA fine-tuning of an open-weight model on the exported chat JSONL.

Used when the server runs with BIZBOT_TRAINER=lora on a machine with an NVIDIA GPU.
    pip install "transformers>=4.46" "peft>=0.13" "trl>=0.12" datasets accelerate bitsandbytes
    python scripts/train_lora.py --data data/job-1/train.jsonl --out data/job-1/adapter

Fine-tuning teaches tone, format and recurring answers. Facts that change (prices,
hours) should stay in the uploaded documents, where RAG reads them fresh.
"""
import argparse


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--base", default="Qwen/Qwen2.5-1.5B-Instruct")
    ap.add_argument("--epochs", type=float, default=3)
    a = ap.parse_args()

    import torch
    from datasets import load_dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig
    from trl import SFTConfig, SFTTrainer

    tok = AutoTokenizer.from_pretrained(a.base)
    model = AutoModelForCausalLM.from_pretrained(
        a.base, device_map="auto",
        quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                               bnb_4bit_compute_dtype=torch.bfloat16))
    ds = load_dataset("json", data_files=a.data)["train"].train_test_split(test_size=0.1, seed=0)
    trainer = SFTTrainer(
        model=model, processing_class=tok, train_dataset=ds["train"], eval_dataset=ds["test"],
        peft_config=LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05, target_modules="all-linear",
                               task_type="CAUSAL_LM"),
        args=SFTConfig(output_dir=a.out, num_train_epochs=a.epochs, per_device_train_batch_size=4,
                       gradient_accumulation_steps=4, learning_rate=2e-4, logging_steps=5,
                       eval_strategy="epoch", save_strategy="epoch", bf16=True, report_to=[]))
    trainer.train()
    trainer.save_model(a.out)
    print("saved adapter to", a.out)


if __name__ == "__main__":
    main()
