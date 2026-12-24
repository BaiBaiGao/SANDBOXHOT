import json,hashlib
def digest(x):
    return hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(',',':')).encode()).hexdigest()
def parse(body,res,decode):
    try:
        if res.get('error') or res['model']!=body['model'] or not isinstance(res['id'],str) or not res['id'].strip() or len(res['choices'])!=1:return 'metadata',None
        u=res['usage']; c=res['choices'][0];m=c['message']
        if not all(type(u[k])==int and u[k]>0 for k in ['prompt_tokens','completion_tokens','total_tokens']) or u['completion_tokens']>body['max_tokens'] or u['prompt_tokens']+u['completion_tokens']!=u['total_tokens']:return 'usage',None
        if c['finish_reason']!='stop':return 'truncated',None
        if any(m.get(k) for k in ('thinking','reasoning','reasoning_content','tool_calls','refusal')) or u.get('reasoning_tokens') or (u.get('completion_tokens_details') or {}).get('reasoning_tokens'):return 'reasoning',None
        code=m['content'].strip(' \r\n\t')
        return ('ok',decode[code]) if code in decode else ('format',None)
    except (TypeError,KeyError,AttributeError,IndexError):return 'malformed',None
