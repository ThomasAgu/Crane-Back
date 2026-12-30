''' CPU and memory limits of the services of an app. '''
import re

STEP = 1.5
MIN_MEMORY_MB = 6
MEMORY_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*([bkmg]?)b?", re.IGNORECASE)
UNITS_MB = {"": 1 / 1024 ** 2, "b": 1 / 1024 ** 2, "k": 1 / 1024, "m": 1, "g": 1024}


def cpu_number(value):
    ''' Number of CPUs, None if there is no limit '''
    if value in (None, ""):
        return None
    number = float(value)
    if not 0.01 <= number < float("inf"):
        raise ValueError(value)
    return number


def memory_mb(value):
    ''' Megabytes, None if there is no limit '''
    if value in (None, ""):
        return None
    match = MEMORY_PATTERN.fullmatch(str(value).strip())
    megabytes = float(match[1]) * UNITS_MB[match[2].lower()] if match else 0
    if megabytes < MIN_MEMORY_MB:
        raise ValueError(value)
    return megabytes


def resource_problems(services):
    ''' What is wrong in the limits of the services '''
    problems = []
    for service in services:
        limits, maximum = _read(service.resources.model_dump() if service.resources else {})
        for name, key, parse in (("CPU", "cpus", cpu_number), ("memoria", "memory", memory_mb)):
            try:
                limit, top = parse(limits.get(key)), parse(maximum.get(key))
            except ValueError:
                problems.append(
                    f"El límite de {name} del servicio '{service.name}' no es válido. Usá por ejemplo "
                    f"{'0.5' if key == 'cpus' else f'256M; el mínimo es {MIN_MEMORY_MB}M'}."
                )
                continue
            if top is not None and (limit is None or top < limit):
                problems.append(
                    f"El máximo de {name} del servicio '{service.name}' necesita un límite que no lo supere."
                )
    return problems


def _read(resources):
    return resources.get("limits") or {}, resources.get("max") or {}


def raise_limits(services):
    ''' Raise the limits of the services in their JSON form up to their maximum. Returns what changed '''
    changes = []
    for service in services:
        limits, maximum = _read(service.get("resources") or {})
        change = {}
        cpus, top = cpu_number(limits.get("cpus")), cpu_number(maximum.get("cpus"))
        if cpus and top and cpus < top:
            change["cpus"] = min(round(cpus * STEP, 2) or 0.01, top)
            limits["cpus"] = f"{change['cpus']:g}"
        memory, top = memory_mb(limits.get("memory")), memory_mb(maximum.get("memory"))
        if memory and top and memory < top:
            change["memory_mb"] = int(min(memory * STEP, top))
            limits["memory"] = f"{change['memory_mb']}M"
        if change:
            changes.append({"service": service["name"], **change})
    return changes


def can_be_raised(services):
    return any(any((_read(service.get("resources") or {})[1]).values()) for service in services)
