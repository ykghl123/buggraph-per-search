"""Minimal OpenAI-compatible chat client (standard library only).

The configuration file holds ``model``, ``url`` and ``api_key_env``.  The key
itself stays in the environment and is never written to disk, logs or errors.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import time
import tomllib
from urllib import error, request
from urllib.parse import urlsplit

_ENV = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_FENCE = re.compile(r'^```(?:json)?\s*|\s*```$')


class LLMError(RuntimeError):
    """A model call failed; the message never contains credentials."""


def load_config(path):
    """Load and validate model endpoint configuration without exposing secrets."""
    path = Path(path).expanduser()
    try:
        cfg = tomllib.loads(path.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f'无法读取模型配置：{path}') from exc
    if 'api_key' in cfg:
        raise ValueError('模型配置不接受明文 api_key，请改用 api_key_env 指向环境变量名')
    model, url, env = cfg.get('model'), cfg.get('url'), cfg.get('api_key_env')
    if not (isinstance(model, str) and model.strip()):
        raise ValueError('模型配置缺少 model')
    parts = urlsplit(url) if isinstance(url, str) else None
    if not parts or parts.scheme not in ('http', 'https') or not parts.netloc or parts.username or parts.password:
        raise ValueError('模型配置的 url 需为 http(s) 地址，且不能内嵌凭证')
    if not (isinstance(env, str) and _ENV.fullmatch(env)):
        raise ValueError('api_key_env 必须是环境变量名（如 BUGSEARCH_API_KEY），不是密钥本身')
    if not os.environ.get(env):
        raise ValueError(f'环境变量 {env} 未设置，未调用模型')
    endpoint = str(url).rstrip('/')
    if not endpoint.endswith('/chat/completions'):
        endpoint += '/chat/completions'
    timeout = cfg.get('timeout', 120)
    if type(timeout) not in (int, float) or not 1 <= timeout <= 600:
        raise ValueError('timeout 需在 1 至 600 秒之间')
    return dict(model=model.strip(), endpoint=endpoint, env=env, timeout=float(timeout))


def parse_json(text):
    """Extract a JSON object from a model response."""
    text = _FENCE.sub('', text.strip())
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end < start:
        raise LLMError('模型未返回 JSON 对象')
    try:
        value = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        raise LLMError('模型返回的 JSON 无法解析') from None
    if not isinstance(value, dict):
        raise LLMError('模型未返回 JSON 对象')
    return value


class Client:
    """Call an OpenAI-compatible chat endpoint with optional disk caching."""

    def __init__(self, config, *, cache=None, retries=3):
        self.config = config
        self.model = config['model']
        self.cache = Path(cache) if cache else None
        self.retries = retries
        self.calls = 0
        self.cached = 0

    def _post(self, body):
        """Send a chat completion request and return its response text."""
        token = os.environ.get(self.config['env'], '')
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        req = request.Request(self.config['endpoint'], data=data, method='POST', headers={
            'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'})
        with request.urlopen(req, timeout=self.config['timeout']) as resp:
            payload = json.loads(resp.read().decode('utf-8'))
        text = payload['choices'][0]['message']['content']
        if not isinstance(text, str) or (token and token in text):
            raise LLMError('模型响应无效')
        return text

    def ask(self, system, user):
        """Return one JSON object; identical prompts are served from the run cache."""
        key = sha256(json.dumps([self.model, system, user], ensure_ascii=False).encode()).hexdigest()
        hit = self.cache / f'{key}.json' if self.cache else None
        if hit and hit.is_file():
            self.cached += 1
            return json.loads(hit.read_text(encoding='utf-8'))
        body = dict(model=self.model, temperature=0, response_format={'type': 'json_object'},
                    messages=[dict(role='system', content=system), dict(role='user', content=user)])
        if self.model.lower().startswith('deepseek'):
            body['thinking'] = {'type': 'disabled'}
        delay, last = 2.0, 'unknown'
        for attempt in range(self.retries + 1):
            try:
                self.calls += 1
                value = parse_json(self._post(body))
                break
            except error.HTTPError as exc:
                last = f'HTTP {exc.code}'
                if exc.code == 400 and 'response_format' in body:
                    body.pop('response_format')  # some gateways reject JSON mode
                    continue
                if exc.code not in (408, 409, 429) and exc.code < 500:
                    raise LLMError(f'模型请求失败：{last}') from None
            except (error.URLError, TimeoutError, OSError) as exc:
                last = type(exc).__name__
            except (KeyError, IndexError, TypeError, ValueError, LLMError) as exc:
                last = str(exc) if isinstance(exc, LLMError) else 'invalid_response'
            if attempt < self.retries:
                time.sleep(delay)
                delay *= 2
        else:
            raise LLMError(f'模型请求失败：{last}')
        if hit:
            hit.parent.mkdir(mode=0o700, exist_ok=True)
            hit.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        return value
