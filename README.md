## CRANE: despliegue de aplicaciones contenerizadas en entornos locales

CRANE es una herramienta diseñada para el despliegue local de aplicaciones en contenedores, enfocada en simplificar las pruebas de entornos distribuidos de forma local. CRANE ofrece una solución liviana y de propósito general con capacidades de ruteo, escalado y monitoreo automático. Orientada a estudiantes, docentes y
desarrolladores que necesiten crear y desplegar servicios en contenedores simulando las características básicas que ofrece un entorno cloud de plataforma como servicio (PaaS).

### Características
- Desplegar imágenes a través de API REST diseñada con Python Fast API.
- Monitoreo y Alertado automático utilizando Prometheus y AlertManager.
- Evaluación de políticas de seguridad y escalado utilizando Open Policy Agent.
- Modelo RBAC para la autenticación y autorización.
- Documentación con Swagger OPEN API.


## 🔗 Videos demostrativos
[DEMO 1: INICIO DE CRANE](https://drive.google.com/file/d/12CNwgmc6HoB1oHBe1uoRmNLRs5ddVTOT/view?usp=sharing)

[DEMO 2: CREAR SERVICIO](https://drive.google.com/file/d/1nvo89CqVDqeXvcTlSXZMz-S5fEIWKCk4/view?usp=sharing)

[DEMO 3: AUTO START DE SERVICIO CAIDO](https://drive.google.com/file/d/1VmrdGA-yz6MwEoNjJf-bVAl4F5pG8qeE/view?usp=sharing)

[DEMO 4: ESCALAMIENTO AUTOMATICO](https://drive.google.com/file/d/1jVokt9Al6N15-3VulOaImbHSVAw03kRh/view?usp=sharing)

[DEMO 5: DESESCALAMIENTO AUTOMATICO](https://drive.google.com/file/d/1CuHOBBpaTs90n10xcEKRHGu6lekBxtEc/view?usp=sharing)
### Se encuentra a su disposición la colección de Postman en el repositorio


### Inicio rápido

Requisitos: Git y Docker con Compose v2.23.1 o posterior (Docker Desktop ya lo incluye).

```sh
git clone https://github.com/ThomasAgu/Crane-Back.git
cd Crane-Back
docker compose up -d --build
```

El primer inicio descarga las imágenes y compila el frontend. Después abre
`http://localhost:3000` y crea una cuenta. Para tener un administrador, configura
`ADMIN_EMAIL` y `ADMIN_PASSWORD` antes de iniciar (ver Configuración).

| Servicio | Dirección |
|---|---|
| Aplicación | http://localhost:3000 |
| API y Swagger | http://localhost:8000/docs |
| Prometheus | http://localhost:9090 |

| Acción | Comando |
|---|---|
| Ver el estado | `docker compose ps` |
| Ver los logs de la API | `docker compose logs -f api` |
| Detener | `docker compose down` |
| Actualizar | `git pull` y `docker compose up -d --build` |

Los puertos solo aceptan conexiones desde tu computadora. La API monta el socket
de Docker y puede controlar el daemon: no la expongas a Internet.

#### Límites de las aplicaciones desplegadas

- Sus puertos y los de su Traefik se publican en `127.0.0.1`, aunque la aplicación pida otra dirección.
- El panel de Traefik está desactivado.
- No llegan a OPA, que decide los permisos, ni a Alertmanager, que envía las alertas: solo CRANE se conecta con
  ellos, por la red interna de Docker.
- Los volúmenes son propios de cada aplicación: se escribe solo la ruta del contenedor, como `/data`. No se
  pueden montar carpetas de la computadora ni el socket de Docker.
- `${NOMBRE}` se pasa como texto: Compose no lo reemplaza por las variables de la API.

Las aplicaciones creadas antes de estos límites toman los puertos nuevos al detenerlas e iniciarlas;
reiniciarlas no alcanza. Si montaban una carpeta de la computadora, la conservan hasta que las edites.

#### Usar la versión de Vercel

https://crane-beige.vercel.app usa el backend que corre en tu computadora. Inicia
CRANE con los comandos anteriores y acepta el permiso de acceso a la red local si
el navegador lo pide. Si no conecta, usa http://localhost:3000.

### Desarrollo

Para compilar una copia local del frontend, define `CRANE_FRONT_CONTEXT` en `.env`
con su ruta.

Para ejecutar la API fuera de Docker, define estas variables en `.env`:

```sh
ALERTMANAGER_CONFIG=alertmanager.host.yml
ALERTMANAGER_COMPOSE=docker-compose.host.yml
OPA_COMPOSE=docker-compose.host.yml
```

Las dos últimas publican Alertmanager (http://localhost:9093) y OPA, que no tienen contraseña: con ellas, una
aplicación desplegada puede inventar alertas o cambiar los permisos. Úsalas solo para desarrollar.

```sh
docker compose up -d opa prometheus alertmanager docker-metrics-exporter
python -m venv .venv
# Windows: .venv\Scripts\activate   Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload
```

Tests y lint, los mismos que ejecuta GitHub Actions en cada push y PR:

```bash
pip install -r requirements-dev.txt
pytest --cov
ruff check .
```

Los tests usan una base temporal y no se conectan a Docker, OPA ni Prometheus. Los de permisos con
OPA real se omiten si `opa` no está instalado; en GitHub Actions siempre se ejecutan. La cobertura
mínima está en `fail_under` de `pyproject.toml`: súbela cuando mejore, no la bajes.

Los tests E2E están en `e2e/` de crane-front y también corren en cada PR de este repositorio, contra la
rama `main` del frontend. Para ejecutarlos en tu computadora, sigue el README de ese repositorio.

### Estructura del código

| Carpeta | Contenido |
|---|---|
| `api/routes` | Endpoints: reciben la petición y llaman a los servicios. |
| `api/services/apps` | Validación, archivo Compose, despliegue, ciclo de vida y consultas de las apps. |
| `api/services/alerts` | Alertas propias, webhook de Alertmanager y acciones. |
| `api/services/monitoring` | Métricas, reportes, exporter de Docker y formato de los streams. |
| `api/services/permissions` | Sesiones, permisos con OPA, roles y usuarios. |
| `api/services/community` | Grupos, tareas, repositorio y notificaciones. |
| `api/services/scenarios` | Escenarios de caos y de carga. |
| `api/db` | Modelos, migraciones y consultas (`crud`). |
| `api/clients` | Conexiones con Docker y OPA. |
| `api/schemas` | Datos que recibe y devuelve la API. |
| `api/files` | Configuración de Prometheus, Alertmanager y OPA. Sus contenedores montan estas carpetas: no las muevas. |
| `docs` | Notas históricas. |

### Acciones de alertas

Una alerta ejecuta una acción al activarse y otra al resolverse. El usuario las elige en cada alerta propia; las
de las alertas globales están en `api/files/rules/policy/alert.json`.

| Acción | Efecto |
|---|---|
| `start_app`, `restart_app` y `stop_app` | Inician, reinician y detienen la aplicación. |
| `rollback_app` | Vuelve a la última configuración que funcionó. |
| `scale_app` | Suma una réplica, hasta el máximo de la aplicación. |
| `deescalate_app` | Vuelve a la cantidad mínima de réplicas. |
| `increase_resources` | Sube la CPU y la memoria un 50 %, sin reiniciar y hasta el máximo de cada servicio. |
| `isolate_app` | Deja la aplicación en marcha pero sin red. |
| `notify_owner` y `notify_admins` | Avisan con una notificación y, si hay una cuenta configurada, por email. |
| `do_nothing` | Solo deja la alerta en el historial. |

- **Volver a la versión anterior:** al editar una aplicación se guarda la configuración que tenía, si funcionaba.
  Se guarda una sola, así que no se puede volver dos veces seguidas. No cambia los datos ni las alertas.
- **Subir recursos:** cada servicio define sus límites en `resources.limits` y hasta dónde pueden subir en
  `resources.max`. No bajan solos: se cambian al editar la aplicación.
- **Aislar:** al iniciar la aplicación se vuelven a crear sus contenedores con sus redes. Los volúmenes se conservan,
  pero los logs anteriores no: revísalos antes de reconectarla.

Las tres le avisan al dueño qué cambió. Si la aplicación no permite el cambio, por ejemplo sumar una réplica con un puerto fijo, se le avisa a su dueño.

Una acción nueva se define en `api/services/alerts/alert_actions.py`, se agrega a `ACTIONS` y se declara en
`api/files/firing_actions.json`.

La API solo acepta alertas de Alertmanager, que se identifica con la clave de
`api/files/monitoring/alertmanager/api_key`. Se genera sola al iniciar y no se versiona.

### Configuración

Copia `.env.example` como `.env` y completa los valores:

| Variable | Uso |
|---|---|
| `JWT_SECRET` | Firma las sesiones. Si falta, se genera una clave temporal y las sesiones se cierran al reiniciar la API. |
| `JWT_EXPIRATION_TIME_MINUTES` | Duración de la sesión en minutos (480 por defecto). |
| `ADMIN_EMAIL` y `ADMIN_PASSWORD` | Crean el primer administrador al iniciar. No modifican un usuario existente. |
| `GOOGLE_CLIENT_ID` | Habilita el inicio de sesión con Google (opcional). |
| `CORS_ORIGINS` | Orígenes que pueden llamar a la API, separados por comas. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` y `SMTP_FROM` | Cuenta que envía los emails de las alertas (opcional). |

Para enviar los emails con Gmail, usa `smtp.gmail.com`, el puerto `587` y una
[contraseña de aplicación](https://support.google.com/accounts/answer/185833), no la de la cuenta. Aplica los
cambios de `.env` con `docker compose up -d`.

La base `sql_app.db` se crea al iniciar la API y no se versiona.

### Documentación de la API
```http://localhost:8000/docs```

## Monitoreo de recursos

El servicio `docker-metrics-exporter` consulta Docker Engine cada 10 segundos
por su API y expone estadísticas de contenedores etiquetados con
`crane_app_id` a Prometheus. Esto permite recolectar métricas por contenedor
tanto en Docker Desktop como en Linux, sin depender de los montajes internos de
cAdvisor. El puerto 9105 solo es accesible en la red Docker; no hace falta
publicarlo en el host. El API consulta Prometheus al solicitar
`/api/v1/reports/{app_id}/stats`; las
transiciones de alertas continúan guardándose en SQLite como historial de
aplicación. Las métricas se consultan desde Prometheus; SQLite ya no almacena
estadísticas históricas de contenedores.

El Compose raíz incluye el stack de monitoreo y lo inicia junto con la API.

Las alertas personalizadas pueden declarar `overrides_global_alert` con el nombre
de una alerta global, por ejemplo `"overrides_global_alert": "service_down"`.
Cuando exista ese override, los webhooks de esa alerta global se ignoran para
esa aplicación en el historial y en la ejecución de acciones; la regla custom
conserva su propia expresión, duración y acciones. Si el campo se omite o es
nulo, ambas alertas funcionan independientemente.
Los reportes de escenarios también omiten esa alerta global para mantener el
mismo comportamiento. Esto no modifica ni resuelve la regla en Prometheus o
Alertmanager: allí seguirá activa mientras su propia expresión siga siendo
verdadera.

Configura `PROMETHEUS_URL` para instalaciones personalizadas. El Compose raíz
configura `http://prometheus:9090` dentro de la red del sistema; al ejecutar la
API en el host, el valor predeterminado es `http://127.0.0.1:9090`.
El recolector de escenarios usa `ALERTMANAGER_API_URL`; Compose la configura
como `http://alertmanager:9093/api/v2/alerts` y, al ejecutar la API en el host,
el valor predeterminado es `http://127.0.0.1:9093/api/v2/alerts`.
Los contenedores de aplicaciones existentes deben redeplegarse una vez para
obtener las etiquetas de aplicación y conectarse a la red administrada por el
Compose raíz.

El muestreo y almacenamiento quedan a cargo de Prometheus; los rangos `1h`,
`1d`, `1w` y `1m` (mes) consultan con una resolución ajustada para limitar la
respuesta a aproximadamente mil puntos. El valor de CPU se expresa como porcentaje de un núcleo.

## Streams en tiempo real (SSE)

La API ofrece streams Server-Sent Events para que la UI reciba actualizaciones
sin consultar periódicamente los endpoints desde el navegador:

- `GET /api/v1/notifications/stream?after_id=<id>` envía eventos
  `notification` nuevos para el usuario autenticado.
- `GET /api/v1/reports/{app_id}/alerts/stream?after_id=<id>` envía transiciones
  de alertas registradas en SQLite como eventos `alert`.
- `GET /api/v1/apps/{app_id}/stats/stream?interval_seconds=5` envía una muestra
  `stats` inmediata y luego toma muestras con el intervalo indicado (1–60 s).
- `GET /api/v1/apps/{app_id}/logs/stream?interval_seconds=2` envía líneas
  nuevas como eventos `logs` (intervalo de 1–30 s).

Los endpoints HTTP existentes continúan disponibles para la carga inicial,
consultas históricas y acciones como marcar una notificación como leída. Los
streams de notificaciones y alertas leen sus registros persistidos, por lo que
no dependen de que una misma instancia de la API haya generado el evento. Los
streams de estadísticas y logs muestrean Docker en el servidor; SSE elimina el
polling del navegador, pero no ese muestreo interno. Para logs, la API pide a
Docker las líneas recientes con timestamps y deduplica las muestras solapadas.

Todos los streams requieren el JWT en el encabezado `Authorization`, igual que
el resto de la API. Como el `EventSource` nativo no permite establecer ese
encabezado, el cliente debe consumir la respuesta `text/event-stream` mediante
`fetch` con `Authorization: Bearer <token>` y procesar el flujo. Para reanudar
notificaciones o alertas desde un punto conocido, enviar `after_id` con el ID
del último evento procesado. Los eventos tienen nombre (`notification`, `alert`,
`stats`, `logs` o `error`), carga JSON y, para notificaciones y alertas, un ID
SSE que permite reanudación.


## Arquitectura de ejecución de escenarios

La ejecución de escenarios permite aplicar una condición controlada de caos o
generar carga HTTP sobre una aplicación desplegada. La orquestación comienza en
`scenario_service.py`; este servicio resuelve los registros de la base de datos y
delega el trabajo en `ExecutionManager`, que coordina la resolución de Docker,
el motor de ejecución, la captura de alertas y la generación del resultado.

Los escenarios disponibles se cargan desde `api/files/scenarios.json` a la tabla
de escenarios durante el inicio de la aplicación. Cada registro define una
categoría (`chaos` o `stress`) y un `function_name`, que identifica el método que
ejecutará el motor correspondiente.

### Flujo de una petición

El endpoint `POST /api/v1/scenario/app/{app_id}/execute` ejecuta el siguiente
flujo. Requiere el JWT del usuario propietario de la aplicación y acepta el ID
del escenario devuelto por `GET /api/v1/scenario/`, `target_scope` (`service` o
`application`) y parámetros acotados. `service` es el default; si se omite
`service_name`, se usa el primer servicio configurado en la aplicación:

```http
POST /api/v1/scenario/app/1/execute
Authorization: Bearer <token>
Content-Type: application/json

{
  "scenario_id": 1,
  "target_scope": "service",
  "service_name": "whoami",
  "duration_seconds": 30,
  "parameters": {
    "latency_ms": 250
  }
}
```

Con `target_scope: "application"` se omite `service_name`. Los escenarios de
chaos afectan todas las réplicas en ejecución de los servicios declarados por
la app y el `traefik-proxy` del proyecto. Para escenarios de stress, las
solicitudes pasan por el proxy usando el primer host configurado en la app. El
proxy se etiqueta con el ID/rol de la app y usa `unless-stopped`; los despliegues
existentes deben redeployarse para recibir estos cambios. El escenario
`dependency_latency` requiere `target_scope: "service"`.

La respuesta JSON incluye `metadata`, `execution` (eventos, duración y error),
`stress_metrics` cuando corresponde, `alert_summary` y `verdict`. La petición
permanece abierta hasta completar el escenario. El endpoint anterior
`POST /api/v1/scenario/{scenario_id}/app/{app_id}` permanece disponible con
valores predeterminados.

La duración permitida es de 5 a 300 segundos. La ejecución valida los
parámetros según el escenario (por ejemplo, hasta 50 usuarios concurrentes,
payloads de hasta 256 KiB y presión de memoria de hasta 512 MiB). Para
`dependency_latency`, `parameters.dependency_name` debe identificar otro
servicio de la misma aplicación. Se rechazan servicios ajenos a la app,
funciones no incluidas en el catálogo y parámetros desconocidos. El reporte se
devuelve al finalizar y no se persiste como historial.

```mermaid
sequenceDiagram
        autonumber
        actor Cliente
        participant Ruta as scenario_routes
        participant Servicio as scenario_service
        participant DB as Base de datos
        participant Manager as ExecutionManager
        participant Resolver as DockerResolver
        participant Docker as Docker / Compose
        participant Alertas as AlertCollector
        participant AM as AlertManager
        participant Motor as ChaosEngine o StressEngine
        participant Reporte as ReportGenerator

        Cliente->>Ruta: POST /api/v1/scenario/app/{app_id}/execute
        Ruta->>Servicio: manage_scenario(db, scenario_id, app_id, user_id, options)
        Servicio->>DB: Buscar escenario y aplicación del usuario
        DB-->>Servicio: Modelos Scenario y App
        Servicio->>Manager: execute(scenario, app, options)
        Manager->>Resolver: resolve(app_name, project_name)
        Resolver->>Docker: Buscar contenedor activo y obtener red/puertos
        Docker-->>Resolver: Contenedor y datos de conexión
        Resolver-->>Manager: AppContext con nombre, contenedor y URL
        Manager->>Manager: Validar parámetros y categoría
        par Captura durante la ejecución
                Manager->>Alertas: start()
                loop Cada 5 segundos
                        Alertas->>AM: GET /api/v2/alerts
                        AM-->>Alertas: Alertas actuales
                        Alertas->>Alertas: Filtrar por app_id o job runtime
                end
        and Aplicar escenario
                alt category = chaos
                        Manager->>Motor: Ejecutar método en el contenedor Docker
                else category = stress
                        Manager->>Motor: Ejecutar método Locust contra service_url
                end
                Motor-->>Manager: Resultado, eventos y métricas
        end
        Manager->>Alertas: stop() y obtener eventos/resumen
        Manager->>Reporte: build(resultado, alertas, metadatos)
        Reporte-->>Manager: ScenarioReport con veredicto
        Manager-->>Servicio: ScenarioReport
        Servicio-->>Ruta: report.to_dict()
        Ruta-->>Cliente: JSON del reporte
```

### Responsabilidades de los componentes

- **`scenario_routes.py`** expone la operación HTTP autenticada y delega la
    ejecución al servicio. El prefijo `/api` se configura en `main.py`.
- **`scenario_service.py`** consulta el escenario y la aplicación mediante
    `scenario_crud.get_by_id` y `app_crud.get_by_id`, limitando la aplicación al
    usuario autenticado y el objetivo a uno de sus servicios. Devuelve `404` si
    no existe alguno de los dos y convierte el reporte del manager en un
    diccionario para la respuesta.
- **`ExecutionManager`** normaliza el escenario en `ScenarioParams` y la app en
    `AppContext`, valida los datos y elige el motor por `category`. También
    garantiza que el recolector se detenga con `finally` y coordina la generación
    del reporte.
- **`DockerResolver`** usa el cliente compartido de Docker para localizar un
    contenedor activo por las etiquetas exactas de proyecto Compose y servicio,
    consultar sus redes y puertos, y construir la URL que recibirá el motor de
    carga. No busca contenedores por coincidencia parcial. Si no encuentra
    contenedor devuelve `404`; si no puede construir una URL utilizable devuelve
    `422`.
- **`ChaosEngine`** ejecuta el método indicado por `function_name` dentro del
    contenedor mediante Docker. Los escenarios de CPU, memoria y disco ejecutan
    `stress-ng` en un contenedor auxiliar `alexeiled/stress-ng:latest`, porque
    las imágenes de las aplicaciones no necesariamente incluyen ese binario.
    El helper se limita en CPU, memoria y procesos y se elimina al terminar; la
    carga compite en el host, pero no se contabiliza como CPU/memoria propia del
    contenedor de la app. Los escenarios de red ejecutan `tc` en un contenedor
    auxiliar `nicolaka/netshoot:v0.13` que comparte el namespace de red del
    servicio; así no requieren que la imagen de la aplicación incluya `tc`.
    Docker descarga la imagen auxiliar cuando no está disponible localmente. Se
    pueden cambiar las imágenes con `CHAOS_STRESS_TOOLS_IMAGE` y
    `CHAOS_NETWORK_TOOLS_IMAGE`. La operación requiere acceso al daemon Docker
    y capacidad `NET_ADMIN` para el helper de red. Antes de reemplazar la
    disciplina raíz, verifica que sea la predeterminada `noqueue`, y elimina la
    regla `tc` al terminar el escenario.
- **`StressEngine`** ejecuta escenarios de Locust contra la URL resuelta, por
    ejemplo carga lineal, tráfico en pico o carga sostenida. Locust corre en un
    proceso hijo aislado para que gevent no aplique monkey-patching al proceso
    FastAPI; devuelve sus métricas al reporte mediante JSON.
- **`AlertCollector`** consulta AlertManager en segundo plano cada cinco segundos
    mientras corre el motor. Obtiene las alertas activas y las correlaciona por
    `app_id` o por el job runtime (`nombre-id`), evitando perder alertas de reglas
    globales y de contenedor sin mezclar alertas de otras aplicaciones. Al
    terminar, el reporte combina esta captura con el historial persistido por el
    webhook de alertas. `kill_container` y `restart_loop` esperan hasta
    `SCENARIO_ALERT_SETTLE_TIMEOUT_SECONDS` (60s por defecto) por una transición
    esperada; si no llega, el reporte marca el resultado como `FAILED` y explica
    el timeout. La espera termina antes cuando las alertas llegan y se estabilizan.
- **`docker_metrics_exporter.py`** publica `container_up` para todos los
    contenedores etiquetados de aplicaciones, incluidos los detenidos, y
    `container_restart_count` para identificar reinicios automáticos. La regla
    `container_down` alerta si el contenedor permanece detenido; `container_restarted`
    registra reinicios breves que se recuperan mediante la política de Docker.
    Ambas se correlacionan por `app_id` y servicio. `service_down` por sí sola
    solo detecta que falle el scrape del target Prometheus.
- **`ReportGenerator`** combina metadatos, resultado del motor, métricas de carga
    (si el escenario es `stress`) y alertas. Calcula `PASSED`, `DEGRADED` o
    `FAILED` según el éxito del motor, los umbrales de rendimiento y las alertas
    inesperadas que sigan activas. Las alertas esperadas se conservan en el
    reporte como evidencia, sin convertir por sí solas el escenario en fallo;
    para cada fingerprint se considera su transición más reciente. Finalmente,
    `ScenarioReport.to_dict()` forma el JSON de respuesta.

El reporte de ejecución se genera al terminar cada petición y se devuelve al
cliente; esta ruta no lo guarda como historial en la base de datos. Es distinto
del sistema de reportes históricos documentado en [`docs/REPORT_SYSTEM.md`](docs/REPORT_SYSTEM.md).


### Endpoint de Prometheus:
```http://localhost:9090```


### Endpoint de AlertManager:
Solo se publica al desarrollar, con `ALERTMANAGER_COMPOSE` (ver Desarrollo).


### Registro
```
curl --location 'http://localhost:8000/api/v1/auth/register' \
--header 'Content-Type: application/json' \
--data-raw '{
    "full_name": "Franco Bellino",
    "email": "franco@gmail.com",
    "password": "123456"
}'
```


### Login
```
curl --location 'http://localhost:8000/api/v1/auth/login' \
--header 'Content-Type: application/json' \
--data-raw '{
    "email": "franco@gmail.com",
    "password": "123456"
}'
```


### Desplegar mi primer servicio


```
curl --location 'http://localhost:8000/api/v1/apps' \
--header 'Content-Type: application/json' \
--header 'Authorization: Bearer <token>' \
--data '{
    "name": "prueba_demo_crane",
    "services": [
        {
            "name": "whoami",
            "image": "traefik/whoami",
            "networks": [
                "crane-net"
            ]
        }
    ]
}'
```
