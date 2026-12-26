"""Run the R5 decision-only adapter on a compact frontier packet."""
import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--packet', required=True, type=Path)
    parser.add_argument('--device', default='cuda:0')
    parser.add_argument('--local-files-only', action='store_true')
    args = parser.parse_args()
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from peft import PeftModel
    packet = json.loads(args.packet.read_text(encoding='utf-8'))
    assert set(packet) == {'schema', 'original_task', 'execution_backend', 'frontier', 'branch_profiles', 'runtime'}
    assert packet['schema'] == 'semserve.value8b.compact.v1'
    config = json.loads((HERE / 'adapter_config.json').read_text(encoding='utf-8'))
    model_id, revision = config['base_model_name_or_path'], config['revision']
    tokenizer = AutoTokenizer.from_pretrained(model_id, revision=revision, local_files_only=args.local_files_only)
    base = AutoModelForCausalLM.from_pretrained(model_id, revision=revision, dtype=torch.bfloat16,
        device_map={'': args.device}, local_files_only=args.local_files_only)
    model = PeftModel.from_pretrained(base, str(HERE), is_trainable=False).eval()
    system = (HERE.parents[1] / 'training/value-r5/system.txt').read_text(encoding='utf-8').strip()
    messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}]
    inputs = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True,
        enable_thinking=False, return_tensors='pt', return_dict=True).to(model.device)
    length = inputs['input_ids'].shape[1]
    assert length + 32 <= 8192, 'Packet exceeds the frozen sequence budget'
    with torch.inference_mode():
        output = model.generate(**inputs, do_sample=False, max_new_tokens=32)
    result = json.loads(tokenizer.decode(output[0, length:], skip_special_tokens=True))
    assert set(result) == {'worth_parallel'} and type(result['worth_parallel']) is bool
    print(json.dumps(result))

if __name__ == '__main__':
    main()
