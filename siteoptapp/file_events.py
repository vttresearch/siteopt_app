import json
import redis
from django.conf import settings

CHANNEL = "siteoptapp:file_changes"


def get_redis_client():
    return redis.Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
    )


def notify_directory_changed(directory):
    with get_redis_client() as client:
        client.publish(
            CHANNEL,
            json.dumps({
                "type": "directory_changed",
                "path": directory,
            }),
        )
