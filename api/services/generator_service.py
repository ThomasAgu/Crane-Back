''' This module contains the functions to CRUD the docker-compose and prometheus yaml files'''
import shutil
import copy
from pathlib import Path
import yaml
from fastapi.responses import JSONResponse
from api.config.proxy import get_config
from api.schemas.app import App
from api.config.constants import (TEMP_FILES_PATH, PROMETHEUS_SCRAPE_INTERVAL, TARGET_PORT,
                                  MONITORING_FILES_PATH, PROMETHEUS_APP_SCRAPES_FILE,
                                  REMOVE_TEMP_FILES, PROMETHEUS_NETWORK_NAME)
from api.db.models import CustomAlert
from sqlalchemy.orm import Session

def write_yaml(obj, path):
    ''' Write yaml file '''
    with open(path, "w", encoding="utf-8") as file:
        yaml.dump_all(obj, file)


def docker_compose_generator(app: App):
    ''' Generate docker-compose.yml file '''
    import copy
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
            path_str = v.get('path', '')
            # Validamos que el binding contenga el separador básico de docker ':'
            if ":" in path_str and not path_str.startswith("/:/:"):
                service_volumes.append(path_str)
        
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
                        'content': (script.get('content') or '\n').replace('$', '$$')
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
            docker_service_config['ports'] = srv_dict['ports']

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

    # Guardar el compose definitivo en disco
    path = app_dir / "docker-compose.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_yaml(yaml_obj, path)

    return {
        "hosts": app_hosts,
        "path": path,
        "yaml": yaml_obj
    }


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


def generate_app_rules_yml(app_id: int, db: Session):
    ''' Generate YAML file for application-specific Prometheus rules '''
    alerts = db.query(CustomAlert).filter(CustomAlert.app_id == app_id).all()

    if not alerts:
        return f"No alerts found for app_id {app_id}"

    rules = []
    for alert in alerts:
        rules.append({
            "alert": alert.alert,
            "expr": alert.expr,
            "for": alert.for_time,
            "labels": {
                "severity": alert.severity,
                "job": f"app-{alert.app_id}"
            },
            "annotations": {
                "summary": alert.summary,
                "description": alert.description
            }
        })

    yaml_obj = [{"groups": [{"name": f"app-{app_id}-rules", "rules": rules}]}]

    path = Path.cwd() / MONITORING_FILES_PATH / "rules" / f"app_{app_id}.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_yaml(yaml_obj, path)

    return {
        "path": str(path),
        "yaml": yaml_obj
    }
