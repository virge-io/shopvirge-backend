# Copyright 2026 The ShopVirge authors
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""One place to build S3 clients, so the storage can be AWS S3 or any S3-compatible service.

Without ``S3_ENDPOINT_URL`` the clients are identical to the ones the backend always created
(AWS, ``S3_REGION``). With it, they talk to that endpoint using path-style addressing, which
MinIO and most S3-compatible stores need.
"""

from typing import Any, Optional

import boto3
from botocore.config import Config

from server.settings import app_settings


def s3_kwargs(
    access_key_id: Optional[str],
    secret_access_key: Optional[str],
    *,
    public: bool = False,
) -> dict[str, Any]:
    """Keyword arguments for ``boto3.client/resource("s3", ...)``.

    ``public=True`` is for clients that only *sign* URLs a browser will use: they sign for the public
    endpoint (``S3_PUBLIC_ENDPOINT_URL``) when one is configured.
    """
    kwargs: dict[str, Any] = {
        "aws_access_key_id": access_key_id,
        "aws_secret_access_key": secret_access_key,
        "region_name": app_settings.S3_REGION,
    }
    endpoint = (app_settings.S3_PUBLIC_ENDPOINT_URL if public else None) or app_settings.S3_ENDPOINT_URL
    if endpoint:
        kwargs["endpoint_url"] = endpoint
        kwargs["config"] = Config(signature_version="s3v4", s3={"addressing_style": "path"})
    return kwargs


def s3_client(access_key_id: Optional[str], secret_access_key: Optional[str], *, public: bool = False):
    return boto3.client("s3", **s3_kwargs(access_key_id, secret_access_key, public=public))


def s3_resource(access_key_id: Optional[str], secret_access_key: Optional[str]):
    return boto3.resource("s3", **s3_kwargs(access_key_id, secret_access_key))
