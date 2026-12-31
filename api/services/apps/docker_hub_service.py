"""
Service for handling Docker Hub API interactions (httpx version)
"""
import logging
import re
import httpx
from typing import List, Dict, Any

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "MyApp/1.0 (+https://example.com)"
}
TIMEOUT = 10.0
IMAGE_PATTERN = re.compile(r"[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9_][A-Za-z0-9._-]*)?")


async def search_docker_images(query: str) -> List[Dict[str, Any]]:
    """
    Search for Docker images on Docker Hub.
    """
    if not query or not query.strip():
        return []

    url = f"https://hub.docker.com/v2/search/repositories/?query={query}"

    try:
        async with httpx.AsyncClient(headers=HEADERS, timeout=TIMEOUT) as client:
            response = await client.get(url)

            if response.status_code != 200:
                logger.error(
                    f"Docker Hub API error {response.status_code}: {response.text}"
                )
                return []

            data = response.json()

            return [
                {
                    "name": item.get("repo_name"),
                    "description": item.get("short_description", ""),
                    "official": item.get("is_official", False),
                    "pulls": item.get("pull_count", 0),
                    "stars": item.get("star_count", 0),
                }
                for item in data.get("results", [])
            ]

    except httpx.TimeoutException:
        logger.error(f"Docker Hub API timeout while searching: {query}")
        return []
    except Exception as e:
        logger.error(f"Error searching Docker images: {str(e)}")
        return []


def _hub_address(image: str):
    ''' Path of an image or of one of its versions in Docker Hub, None if it belongs to another registry '''
    repository, separator, tag = image.partition(":")
    parts = repository.split("/")
    if "@" in image or len(parts) > 2 or (len(parts) == 2 and ("." in parts[0] or parts[0] == "localhost")):
        return None
    if not IMAGE_PATTERN.fullmatch(image):
        return None
    path = repository if len(parts) == 2 else f"library/{repository}"
    # Without a version Docker looks for this one, which not every image has
    return f"{path}/tags/{tag if separator else 'latest'}"


async def get_image_details(image_name: str) -> Dict[str, Any]:
    """
    Get detailed information about an image, or one of its versions. `exists` is missing if Docker Hub
    does not answer.
    """
    if not image_name:
        return {}

    address = _hub_address(image_name)
    if not address:
        # Another registry: it cannot be checked here
        return {"exists": None}
    url = f"https://hub.docker.com/v2/repositories/{address}"

    try:
        async with httpx.AsyncClient(headers=HEADERS, timeout=TIMEOUT) as client:
            response = await client.get(url)

            if response.status_code == 404:
                return {"exists": False}
            if response.status_code != 200:
                logger.error(
                    f"Docker Hub API error {response.status_code}: {response.text}"
                )
                return {}

            data = response.json()

            return {
                "exists": True,
                "name": data.get("name"),
                "namespace": data.get("namespace"),
                "description": data.get("description", ""),
                "full_description": data.get("full_description", ""),
                "is_official": data.get("is_official", False),
                "pull_count": data.get("pull_count", 0),
                "star_count": data.get("star_count", 0),
                "last_updated": data.get("last_updated"),
            }

    except httpx.TimeoutException:
        logger.error(f"Docker Hub API timeout for {image_name}")
        return {}
    except Exception as e:
        logger.error(f"Error getting details for {image_name}: {str(e)}")
        return {}