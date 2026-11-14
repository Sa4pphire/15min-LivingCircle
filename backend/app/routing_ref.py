"""Immutable SQL routing identity, independent of resident snapshot graph IDs."""
from dataclasses import dataclass


@dataclass(frozen=True)
class RoutingRegionRef:
    region_id: str
    version_id: str
    routing_model_version: int = 1

    def __post_init__(self):
        for value in (self.region_id, self.version_id):
            if not isinstance(value, str) or not value or len(value) > 128:
                raise ValueError('Routing region identity must contain bounded strings')
        if type(self.routing_model_version) is not int or self.routing_model_version <= 0:
            raise ValueError('Routing model version must be a positive integer')

    def as_dict(self):
        return {'regionId': self.region_id, 'versionId': self.version_id,
                'routingModelVersion': self.routing_model_version}
