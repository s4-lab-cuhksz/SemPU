"""Reject a malformed prediction; never complete or execute guessed tool arguments."""
import json
from types import FunctionType
import prediction_wire as original

def malformed_prediction(raw):
    if not isinstance(raw,str) or len(raw.encode("utf-8"))>original.LIMIT:
        return False
    try:
        json.loads(raw,object_pairs_hook=original._object,parse_constant=original._not_number)
    except json.JSONDecodeError:
        return True
    except (RecursionError, ValueError):
        return False
    return False

def bind(fn,**scope):
    return FunctionType(fn.__code__,dict(fn.__globals__,**scope),fn.__name__,fn.__defaults__,fn.__closure__)

inspect_prediction=bind(original._inspect,matches_archived_shape=malformed_prediction)
lines=bind(original.prediction_lines,_inspect=inspect_prediction)

