"""Three probability heads -> existing Runtime control envelope. No fourth head."""
import math
from .classifier_input_v2 import project_context, ACTION_LABELS, WIDTH_LABELS, WORKLOAD_LABELS, INPUT_VERSION
from .parallel_control_v2 import PredictionV2

class ThreeHeadAdapterV2:
    def __init__(self, backend, *, model_version, input_version, temperature=1.0):
        if input_version!=INPUT_VERSION: raise ValueError('classifier input version mismatch')
        if not model_version or model_version=='mock-v2': raise ValueError('explicit model version required')
        if not math.isfinite(temperature) or temperature<=0: raise ValueError('invalid calibration temperature')
        self.backend=backend;self.model_version=model_version;self.temperature=temperature
    def predict(self,context):
        projected=project_context(context)
        outputs=self.backend.predict(projected)
        if set(outputs)!= {'action','width','workload_level'}: raise ValueError('exactly three probability heads required')
        probs={}
        for key,n in [('action',3),('width',4),('workload_level',3)]:
            values=outputs[key]
            if len(values)!=n or any(not math.isfinite(v) or v<0 or v>1 for v in values) or abs(sum(values)-1)>1e-5:
                raise ValueError('invalid probabilities: '+key)
            probs[key]=list(values)
        calibrated=[v**(1/self.temperature) for v in probs['action']];total=sum(calibrated)
        calibrated=[v/total for v in calibrated]
        a=max(range(3),key=lambda i:calibrated[i]);w=max(range(4),key=lambda i:probs['width'][i]);l=max(range(3),key=lambda i:probs['workload_level'][i])
        return PredictionV2(action=ACTION_LABELS[a],width=None,
            width_bucket=WIDTH_LABELS[w] if a==2 else None,workload_level=WORKLOAD_LABELS[l],
            confidence=calibrated[a],model_version=self.model_version,evidence_ids=(),
            reason='three_head_adapter; evidence attribution unavailable',input_version=projected.input_version,
            input_fingerprint=projected.fingerprint())

class MockThreeHeadsV2:
    """Fixture selected from projected facts, never run IDs or expected answers."""
    def __init__(self,rules=(),default=None):
        self.rules=rules
        self.default=default or {'action':[1.,0.,0.],'width':[1.,0.,0.,0.],'workload_level':[1.,0.,0.]}
    def predict(self,projected):
        for rule in self.rules:
            if rule.get('event') not in (None,projected.features['event']):continue
            if 'tool' in rule and not any(o['tool']==rule['tool'] for o in projected.features['observations']):continue
            return rule['outputs']
        return self.default
