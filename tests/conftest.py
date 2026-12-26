"""在 pytest 进程内复用相同 YAML 内容的解析结果。"""

import pickle

import yaml


_original_safe_load = yaml.safe_load
_yaml_cache = {}


def _cached_safe_load(stream):
    if not isinstance(stream, (str, bytes)):
        return _original_safe_load(stream)

    key = (type(stream), stream)
    blob = _yaml_cache.get(key)
    if blob is None:
        result = _original_safe_load(stream)
        try:
            blob = pickle.dumps(result, protocol=pickle.HIGHEST_PROTOCOL)
        except (AttributeError, TypeError, pickle.PicklingError, RecursionError):
            return result
        _yaml_cache[key] = blob

    # 首次解析与命中均返回独立对象，保留同一文档内部的 YAML alias 关系。
    return pickle.loads(blob)


def pytest_configure():
    yaml.safe_load = _cached_safe_load


def pytest_unconfigure():
    yaml.safe_load = _original_safe_load
    _yaml_cache.clear()
