''' Service to manage Open Policy Agent service '''
from fastapi import HTTPException
from python_on_whales import docker


RULES_CONTAINER = "opa"


async def start_rules():
    ''' Start Open Policy Agent service '''
    try:
        docker.container.start(RULES_CONTAINER)
        return {"message": "Rules started successfully"}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error starting rules. {e}") from e


async def stop_rules():
    ''' Stop Open Policy Agent service '''
    try:
        docker.container.stop(RULES_CONTAINER)
        return {"message": "Rules stopped successfully"}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail="Error stopping rules. Please check if the rules service is running") from e


async def restart_rules():
    ''' Restart Open Policy Agent service '''
    try:
        docker.container.restart(RULES_CONTAINER)
        return {"message": "Rules restarted successfully"}
    except Exception as e:
        raise HTTPException(
            status_code=500, detail="Error restarting rules. Please check if the rules service is running") from e
