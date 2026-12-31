''' Explains the errors of Docker to someone who is learning to use it. '''
import re

from python_on_whales.exceptions import DockerException

PROBLEMS = (
    (r"manifest for (\S+) not found|pull access denied for ([^\s,]+)|repository (\S+) not found",
     "La imagen '{0}' no existe en Docker Hub o es privada. Revisá el nombre y la versión."),
    (r"no matching manifest for (\S+)",
     "La imagen no tiene una versión para el procesador de esta computadora ({0}). Probá con otra versión."),
    (r"toomanyrequests",
     "Docker Hub alcanzó su límite de descargas. Esperá un rato y volvé a intentar."),
    (r"Bind for [\d.]+:(\d+) failed|exposing port TCP [\d.]+:(\d+)|listen tcp[46]? [\d.]+:(\d+)",
     "El puerto {0} de la computadora ya está en uso. Elegí otro o detené lo que lo ocupa."),
    (r"no space left on device", "No queda espacio en el disco para descargar la imagen."),
    (r"Pool overlaps with other one", "La red choca con otra que ya existe en Docker."),
    (r"Cannot connect to the Docker daemon", "Docker no está respondiendo. Comprobá que esté abierto."),
    (r"executable file not found|exec: \"([^\"]+)\"",
     "El comando de inicio '{0}' no existe dentro de la imagen. Revisá cómo está escrito."),
)


def explain(error: Exception):
    ''' What went wrong and how to fix it. What is not known is shown as Docker said it '''
    if not isinstance(error, DockerException):
        return str(getattr(error, "detail", None) or error)
    output = error.stderr or error.stdout or ""
    for pattern, message in PROBLEMS:
        if match := re.search(pattern, output, re.IGNORECASE):
            return message.format(next((group for group in match.groups() if group), ""))
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return f"Docker respondió: {' '.join(lines[-2:])}" if lines else "Docker no pudo completar la operación."


def stopped_service(container, name, state):
    ''' Why a container is not running, with the end of its logs '''
    try:
        logs = container.logs(tail=8).strip()
    except Exception:
        logs = ""
    if logs:
        return f"El servicio '{name}' no se mantiene en marcha ({state}). Sus últimos mensajes:\n{logs[-1200:]}"
    return (
        f"El servicio '{name}' no se mantiene en marcha ({state}) y no dejó ningún mensaje. "
        "Es común en imágenes que necesitan un comando de inicio, como 'node'."
    )
