"""etaroute: deterministic, explainable placement of CI jobs and test shards across a few machines."""
from .cli import load_fleet, load_history, load_samples, read_status
from .engine import make_job, place, plan_shards

__all__ = ['load_fleet', 'load_history', 'load_samples', 'read_status', 'make_job', 'place', 'plan_shards']
__version__ = '0.1.0'
