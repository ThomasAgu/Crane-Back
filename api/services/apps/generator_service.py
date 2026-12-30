''' This module contains the functions to CRUD the docker-compose and prometheus yaml files'''
import shutil
import copy
import re
from pathlib import Path
import yaml
from api.config.proxy import get_config
from api.schemas.app import App
from api.services.apps.app_validation import mounts_host_path, own_volume
from api.config.constants import (TEMP_FILES_PATH, PROMETHEUS_SCRAPE_INTERVAL, TARGET_PORT,
                                  PROMETHEUS_APP_SCRAPES_FILE,
                                  REMOVE_TEMP_FILES, PROMETHEUS_NETWORK_NAME)

def write_yaml(obj, path):
    ''' Write yaml file '''
    with open(path, "w", encoding="utf-8") as file:
        yaml.dump_all(obj, file)


def _service_volume(path: str):
    ''' Volume for Compose, or None if it is not valid. New apps cannot mount folders of the host;
    the ones saved before that rule keep them until they are edited '''
    return path if mounts_host_path(path) else own_volume(path)


def _local_port(port: str):
    ''' Publish a port only on this computer, whatever address the app asks for '''
    *_, host_port, container_port = ["", *port.rsplit(":", 2)]
    return f"127.0.0.1:{host_port}:{container_port}"


def _literal(value):
    ''' Stop Compose from replacing ${NAME} with the environment of the API, which has its secrets '''
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, dict):
        return {key: _literal(item) for key, item in value.items()}
    return [_literal(item) for item in value] if isinstance(value, list) else value


def docker_compose_generator(app: App):
    ''' Generate docker-compose.yml file '''
    from pathlib import Path
    
    app = copy.deepcopy(app)
    proxy = get_config(app.name)

    if not proxy:
        raise ValueError("Wrong proxy config detected")
    proxy.setdefault("labels", {}).update({
        "crane_app_id": str(app.id),
        "crane_service": "application",
    })

    # Carpeta base para esta aplicación en particular
    app_dir = Path.cwd() / TEMP_FILES_PATH / app.name

    yaml_obj = [
        {
            "networks": {
                "prometheus-net": {
                    "name": PROMETHEUS_NETWORK_NAME,
                    "external": True,
                },
                "crane-net": {}
            },
            'services': {
                proxy['name']: {
                    'image': proxy['image'],
                    'command': proxy['command'],
                    'ports': proxy['ports'],
                    'volumes': proxy['volumes'],
                    'networks': proxy['networks'],
                    'labels': proxy['labels'],
                    'restart': proxy.get('restart', 'unless-stopped'),
                }
            }
        }
    ]
    
    app_hosts = []

    for service in app.services:
        srv_dict = service.model_dump(by_alias=True)
        name = srv_dict.pop('name', None)
        
        # 1. Mapeo y Saneamiento de Volúmenes del Usuario
        volumes_raw = srv_dict.pop('volumes', [])
        service_volumes = []
        for v in volumes_raw:
            volume = _service_volume(v.get('path', ''))
            if volume:
                service_volumes.append(volume)
        
        # 2. PROCESAMIENTO DE SCRIPTS INICIALES (Startup Scripts)
        startup_scripts = srv_dict.pop('startup_scripts', [])
        service_configs = []
        if startup_scripts:
            for index, script in enumerate(startup_scripts):
                script_name = script.get('name')
                if script_name:
                    # Compose copia el contenido al contenedor, sin depender de rutas del host
                    config_name = f"{name}-script-{index}"
                    yaml_obj[0].setdefault('configs', {})[config_name] = {
                        'content': script.get('content') or '\n'
                    }
                    # Lo montamos en el directorio de trabajo de la app. Ej: /app/index.js
                    service_configs.append({
                        'source': config_name,
                        'target': f"/app/{script_name}",
                    })

        # 3. Mapeo de Redes
        networks_raw = srv_dict.pop('networks', [])
        service_networks = []
        for net in networks_raw:
            net_name = net['name'].replace(" ", "_")
            service_networks.append(net_name)
            if net_name not in yaml_obj[0]['networks']:
                yaml_obj[0]['networks'][net_name] = {"driver": "bridge"}

        if "crane-net" not in service_networks:
            service_networks.append("crane-net")

        # 4. Etiquetas (Labels) de Traefik
        labels = srv_dict.get('labels', [])
        labels.extend([
            f"a.label.name={app.name}", 
            f"traefik.http.routers.{app.name}-{name}.rule=Host(`{app.name}-{name}.docker.localhost`)"
        ])
        app_hosts.append(f"{app.name}-{name}.docker.localhost")

        # 5. Estructurar el diccionario del servicio
        restart_policy = srv_dict.pop('restart_policy', 'unless-stopped')
        
        docker_service_config = {
            'image': srv_dict.get('image'),
            'networks': service_networks,
            'labels': labels + [
                f"crane_app_id={app.id}",
                f"crane_service={name}",
            ],
            'restart': restart_policy,
            # Le asignamos la carpeta /app como espacio de ejecución para Node
            'working_dir': '/app' 
        }

        # Soporte nativo para el command ("node index.js")
        if srv_dict.get('command'):
            docker_service_config['command'] = srv_dict['command']

        if srv_dict.get('ports'):
            docker_service_config['ports'] = [_local_port(port) for port in srv_dict['ports']]

        if service_volumes:
            docker_service_config['volumes'] = service_volumes

        if service_configs:
            docker_service_config['configs'] = service_configs

        if srv_dict.get('environment'):
            docker_service_config['environment'] = srv_dict['environment']

        if srv_dict.get('resources') and srv_dict['resources'].get('limits'):
            limits = srv_dict['resources']['limits']
            clean_limits = {k: v for k, v in limits.items() if v is not None}
            if clean_limits:
                docker_service_config['deploy'] = {'resources': {'limits': clean_limits}}

        yaml_obj[0]['services'][name] = docker_service_config

    yaml_obj = _literal(yaml_obj)

    # Guardar el compose definitivo en disco
    path = app_dir / "docker-compose.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_yaml(yaml_obj, path)

    return {
        "hosts": app_hosts,
        "path": path,
        "yaml": yaml_obj
    }


def replace_inherited_folders(app_name: str, containers):
    ''' Compose gives a new container the mounts of the previous one, even folders of the host that the
    app no longer declares. A volume with a name replaces them; from then on Compose keeps it '''
    path = Path.cwd() / TEMP_FILES_PATH / app_name / "docker-compose.yml"
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    changed = False
    for container in containers:
        name = (container.config.labels or {}).get("com.docker.compose.service")
        service = compose["services"].get(name)
        if not service:
            continue
        volumes = service.get("volumes", [])
        declared = {volume.split(":")[1] for volume in volumes if ":" in volume}
        declared.update(config["target"] for config in service.get("configs", []))
        for mount in container.mounts or []:
            if mount.type != "bind" or mount.destination in declared:
                continue
            volume_name = name + re.sub("[^a-zA-Z0-9]+", "-", mount.destination)
            volumes = [volume for volume in volumes if volume != mount.destination]
            volumes.append(f"{volume_name}:{mount.destination}")
            declared.add(mount.destination)
            compose.setdefault("volumes", {})[volume_name] = {}
            service["volumes"] = volumes
            changed = True
    if changed:
        write_yaml([compose], path)


def docker_compose_remove(app_path_name: str):
    ''' Remove docker-compose.yml file '''
    if REMOVE_TEMP_FILES:
        path = Path.cwd() / TEMP_FILES_PATH / app_path_name
        shutil.rmtree(path)
        return "App removed"
    else:
        return "App not removed because REMOVE_TEMP_FILES is False"


def _read_app_scrapes():
    ''' Read the scrape jobs of the deployed apps '''
    path = Path.cwd() / PROMETHEUS_APP_SCRAPES_FILE
    if not path.exists():
        return []
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("scrape_configs") or []


def _write_app_scrapes(scrapes):
    ''' Write the scrape jobs of the deployed apps '''
    path = Path.cwd() / PROMETHEUS_APP_SCRAPES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"scrape_configs": scrapes}
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return data


def prometheus_scrape_generator(app_name: str, app_ip: str):
    ''' Add or update the scrape job of an app '''
    scrapes = [scrape for scrape in _read_app_scrapes() if scrape["job_name"] != app_name]
    scrapes.append({
        "job_name": app_name,
        "scrape_interval": PROMETHEUS_SCRAPE_INTERVAL,
        "static_configs": [{"targets": [f"{app_ip}:{TARGET_PORT}"]}],
    })
    return _write_app_scrapes(scrapes)


def prometheus_scrape_remove(app_name: str):
    ''' Remove the scrape job of an app '''
    return _write_app_scrapes(
        [scrape for scrape in _read_app_scrapes() if scrape["job_name"] != app_name])
