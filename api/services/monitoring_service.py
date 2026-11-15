''' This module contains the services for starting, stopping and restarting the monitoring services. '''
from fastapi import HTTPException
from python_on_whales import docker
from api.services.generator_service import prometheus_yaml_generator

MONITORING_CONTAINERS = [
    "prometheus",
    "alertmanager",
    "docker-metrics-exporter",
]

async def start_monitoring():
    ''' Start Prometheus and Alert Manager services'''
    try:
        prometheus_yaml_generator()
        docker.container.start(MONITORING_CONTAINERS)
        return {"message": "Monitoring started successfully"}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error starting monitoring. {e}") from e


async def stop_monitoring():
    ''' Stop Prometheus and Alert Manager services '''
    try:
        docker.container.stop(MONITORING_CONTAINERS)
        return {"message": "Monitoring stopped successfully"}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail="Error stopping monitoring. Please check if the monitoring service is running") from e


async def restart_monitoring():
    ''' Restart Prometheus and Alert Manager services '''
    try:
        docker.container.restart(MONITORING_CONTAINERS)
        return {"message": "Monitoring restarted successfully"}
    except Exception:
        raise HTTPException(
            status_code=500, detail="Error restarting monitoring. Please check if the monitoring service is running.") from None
