import datetime
import os
import sys
import json
import csv
import io
import shutil
import uuid
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import openpyxl
import spinedb_api.exception
from openpyxl.utils import range_boundaries
from spinedb_api import DatabaseMapping, purge, helpers
from django.http import JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie, csrf_exempt
from django.conf import settings
from django.core.cache import cache
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from .file_events import CHANNEL, get_redis_client


IN_CONTAINER = os.environ.get("RUNNING_IN_CONTAINER", False)
WORK_DIR = "work_container" if IN_CONTAINER else "work"
CONFIG_FILE = "config.json"
DOKKEN_DATA_DIR = (Path(settings.BASE_DIR) / "siteopt_data" / "dokken").resolve()
DOKKEN_LIGHT_DATA_DIR = (Path(settings.BASE_DIR) / "siteopt_data" / "dokken_light").resolve()
EXAMPLE_INPUT_DATA_DIR = (Path(settings.BASE_DIR) / "siteopt_toolbox" / "example_data").resolve()
PROJECT_DATA_DIR = (Path(settings.BASE_DIR) / "siteopt_toolbox").resolve()
SERVER_CONFIG_PATH = Path(os.environ.get("SPINE_SERVER_CONFIG", Path(settings.BASE_DIR) / "server_config.txt")).resolve()
WORK_ROOT = Path(Path(settings.BASE_DIR) / WORK_DIR).resolve()
CONFIG_ROOT = Path(os.environ.get("CONFIG_ROOT", WORK_ROOT / "_config")).resolve()
PYTHON_EXECUTABLE = sys.executable
INPUT_DATA_SQLITE_FILE = Path(".spinetoolbox", "items", "input_data", "elexia_input.sqlite")
OUTPUT_DB_SQLITE_FILE = Path(".spinetoolbox", "items", "output_db", "output db.sqlite")
_MOD_SCRIPT_NAME = "mod_script.py"
METADATA_FILENAME = "meta.txt"
HEARTBEAT_INTERVAL = 15  # seconds (10–15 is ideal)


class ClientConfigData(dict):
    def __init__(self, *args, config_path: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.config_path = config_path


# def get_input_data_path() -> str:
#     return str(INPUT_DATA_DIR)


def get_dokken_data_path() -> str:
    return str(DOKKEN_DATA_DIR)


def get_dokken_light_data_path() -> str:
    return str(DOKKEN_LIGHT_DATA_DIR)


def get_example_input_data_path() -> str:
    return str(EXAMPLE_INPUT_DATA_DIR)


def get_project_data_path() -> str:
    return str(PROJECT_DATA_DIR)


def get_config_file_dir(client_id) -> Path:
    return (CONFIG_ROOT / client_id).resolve()


def get_client_work_root(client_id: str) -> str:
    """Root directory containing all work folders for this client.
    Must be a path that BOTH backend and spine_engine containers can access."""
    return str((WORK_ROOT / client_id).resolve())


@csrf_exempt
def login_view(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)
    data = json.loads(request.body)
    user = authenticate(
        request,
        username=data.get("username"),
        password=data.get("password"),
    )
    if user is None:
        return JsonResponse({"error": "Invalid credentials"}, status=401)
    login(request, user)
    return JsonResponse({"ok": True})


def logout_view(request):
    logout(request)
    return JsonResponse({"ok": True})


def me_view(request):
    if not request.user.is_authenticated:
        return JsonResponse({"authenticated": False}, status=401)
    return JsonResponse({
        "authenticated": True,
        "username": request.user.username,
    })


def users(request):
    userss = list(User.objects.values_list("username", flat=True))
    return JsonResponse({"users": userss})


@csrf_exempt
def register_user(request):
    data = json.loads(request.body)
    username = data.get("username")
    password = data.get("password")
    if not username or not password:
        return JsonResponse({"error": "Missing fields"}, status=400)
    if User.objects.filter(username=username).exists():
        return JsonResponse({"error": "Username already exists"}, status=400)
    User.objects.create_user(username=username, password=password)
    return JsonResponse({"ok": True})


def list_results(project_path):
    root = Path(project_path) / ".spinetoolbox" / "items" / "extract_results" / "output"
    if not root.exists():
        return {}
    runs = {}
    for run_dir in root.iterdir():
        if not run_dir.is_dir():
            continue
        results_file = run_dir / "results.xlsx"
        if not results_file.exists():
            continue
        run_name = run_dir.name
        runs[run_name] = [{
            "run": run_name,
            "path": str(results_file)
        }]
    return dict(sorted(runs.items(), key=lambda x: x[0], reverse=True))


def list_projects_with_results(client_id):
    config = get_client_config(client_id)
    projects = config.get("work_folders", {})
    projects_with_results = []
    for name, path in projects.items():
        results_root = Path(path) / ".spinetoolbox" / "items" / "extract_results" / "output"
        if not results_root.exists():
            continue
        # check if any results.xlsx exists
        has_results = any(results_root.rglob("results.xlsx"))
        if has_results:
            projects_with_results.append({
                "name": name,
                "path": path
            })
    projects_with_results.sort(key=lambda x: x["name"].lower())
    return projects_with_results


@ensure_csrf_cookie
def health_check(request):
    """For polling the backend."""
    return JsonResponse({"status": "ok"})


@login_required
def settings(request):
    client_id = request.user.username
    client_config = get_client_config(client_id)
    work_root = get_client_work_root(client_id)
    active_work_folders = {}
    # Edit work_folders so when in container, only the projects in the container work folder are returned
    for key, value in client_config["work_folders"].items():
        # key is project name, value is the path
        if value.startswith(work_root):
            active_work_folders[key] = value
    client_config["work_folders"] = active_work_folders
    print(f"[{client_id}] projects:{client_config['work_folders']}")
    response = JsonResponse({"success": True, "data": {"client_id": client_id, "configs": client_config}})
    return response


def get_client_config(client_id):
    """Returns config dict from the config file for given client id."""
    config_file_dir = get_config_file_dir(client_id)
    config_file_path = config_file_dir / CONFIG_FILE

    if not os.path.exists(str(config_file_dir)):
        make_dir(str(config_file_dir))
        print(f"Created directory:{str(config_file_dir)}")
        make_config_file(str(config_file_path))
    else:
        if not os.path.exists(str(config_file_path)):
            make_config_file(str(config_file_path))
    return ClientConfigData(read_config_file(str(config_file_path)), config_path=str(config_file_path))


def remove_work_folder(client_id: str, work_folder_name: str):
    if not work_folder_name:
        return {"success": False, "error": "Missing work_folder"}
    config_fpath = get_config_file_dir(client_id) / CONFIG_FILE
    cfg = read_config_file(str(config_fpath))
    work_folders = cfg.get("work_folders", {})
    if work_folder_name not in work_folders:
        return {"success": False, "error": f"Unknown work folder: {work_folder_name}"}
    # Soft remove: only remove from config, keep files on disk
    work_folders.pop(work_folder_name, None)
    edit_config_file(config_fpath, {"work_folders": work_folders})
    return {"success": True, "data": {}}


def list_existing_work_folders(client_id: str):
    config_fpath = get_config_file_dir(client_id) / CONFIG_FILE
    print(f"config_fpath:{str(config_fpath)}")
    root = get_client_work_root(client_id)
    if not os.path.exists(root):
        return {"success": True, "data": []}
    cfg = read_config_file(str(config_fpath))
    active = cfg.get("work_folders", {})
    active_paths = set(os.path.abspath(p) for p in active.values())
    out = []
    for entry in os.listdir(root):
        p = os.path.join(root, entry)
        if not os.path.isdir(p):
            continue
        # only show projects not currently in view
        if os.path.abspath(p) in active_paths:
            continue
        # (optional) sanity check: looks like a Spine Toolbox project
        if not validate_project_path(p)["success"]:
            continue
        out.append({"name": entry, "path": p})
    out.sort(key=lambda x: x["name"].lower())
    return {"success": True, "data": out}


def add_existing_work_folder(client_id: str, name: str, path: str):
    if not name or not path:
        return {"success": False, "error": "Missing work_folder or path"}
    if not os.path.exists(path):
        return {"success": False, "error": f"Path does not exist: {path}"}
    config_fpath = get_config_file_dir(client_id) / CONFIG_FILE
    # Ensure this is under the client work root (prevents adding arbitrary dirs)
    cfg = read_config_file(str(config_fpath))
    # You can also pass client_id and check get_client_work_root(client_id)
    # For now, at least validate it is a project
    if not validate_project_path(path)["success"]:
        return {"success": False, "error": "Folder is not a valid Spine Toolbox project"}
    work_folders = cfg.get("work_folders", {})
    work_folders[name] = path
    edit_config_file(config_fpath, {"work_folders": work_folders})
    return {"success": True, "data": {}}


def fetch_scenarios_from_input_db(client_id, configs):
    db_key = configs["db_key"]
    client_root = Path(get_client_work_root(client_id))
    sqlite_fpath = (client_root / configs["work_folder"] / INPUT_DATA_SQLITE_FILE).resolve()
    if not os.path.exists(sqlite_fpath):
        return JsonResponse({"success": False, "error": f"SQLite file {sqlite_fpath} doesn't exist"})
    scenario_names = list()
    with DatabaseMapping("sqlite:///" + str(sqlite_fpath)) as db_map:
        scenarios = db_map.find_by_type(db_key)  # scenarios is a list-of-PublicItems
        for scenario in scenarios:
            scenario_names.append(scenario["name"])
    return JsonResponse({"success": True, "data": {"scenarios": scenario_names}})


def add_scenario(client_id, scenario_name, project_name):
    client_root = Path(get_client_work_root(client_id))
    sqlite_fpath = (client_root / project_name / INPUT_DATA_SQLITE_FILE).resolve()
    if not os.path.exists(sqlite_fpath):
        return JsonResponse({"success": False, "error": f"Input data SQlite file {sqlite_fpath} doesn't exist"})
    with DatabaseMapping("sqlite:///" + str(sqlite_fpath)) as db_map:
        # Add scenario item
        items, errors = db_map.add_items("scenario", {"name": scenario_name})
        if isinstance(errors, list) and len(errors) > 0:
            print(f"Something went wrong when adding scenarios. Errors: {errors}")
        try:
            db_map.commit_session(f"Add scenario {scenario_name}")
        except spinedb_api.exception.NothingToCommit:
            print("Nothing to commit")
        except spinedb_api.exception.SpineDBAPIError as e:
            print(f"Commit failed: {e}")
    return JsonResponse({"success": True, "data": {}})


def remove_scenario(client_id, scenario_name, project_name):
    client_root = Path(get_client_work_root(client_id))
    sqlite_fpath = (client_root / project_name / INPUT_DATA_SQLITE_FILE).resolve()
    if not os.path.exists(sqlite_fpath):
        return JsonResponse({"success": False, "error": f"Input data SQlite file {sqlite_fpath} doesn't exist"})
    with DatabaseMapping("sqlite:///" + str(sqlite_fpath)) as db_map:
        # Remove scenario item
        # scenario_table = db_map.mapped_table("scenario")
        # scenario_item = db_map.item(scenario_table, {})
        scenario = db_map.scenario(name=scenario_name)
        scenario.remove()
        try:
            db_map.commit_session(f"Remove scenario {scenario_name}")
        except spinedb_api.exception.NothingToCommit:
            print("Nothing to commit")
        except spinedb_api.exception.SpineDBAPIError as e:
            print(f"Commit failed: {e}")
    return JsonResponse({"success": True, "data": {}})


def purge_output_db(client_id, path):
    sqlite_fpath = (path / OUTPUT_DB_SQLITE_FILE).resolve()
    if not os.path.exists(sqlite_fpath):
        return JsonResponse({"success": False, "error": f"SQLite file {sqlite_fpath} doesn't exist"})
    db_url = "sqlite:///" + str(sqlite_fpath)
    purge_retval = purge.purge_url(db_url, None, logger=None)
    if not purge_retval:
        return JsonResponse({"success": False, "error": f"purging db {db_url} failed"})
    freed, unit = helpers.vacuum(db_url)
    return JsonResponse({"success": True, "data": {"msg": f"{freed} {unit} freed from output database"}})


def delete_project(client_id, path):
    if not os.path.exists(path):
        # Return True because it's probably been deleted manually
        return JsonResponse({"success": True, "data": {}})
    # Remove path from disk
    try:
        shutil.rmtree(path)
    except OSError as e:
        return JsonResponse({"success": False, "error": f"Deleting project failed. [OSError] {e}"})
    # No need to edit config file because the project name and path have been removed from the config file
    # when the tab was closed.
    return JsonResponse({"success": True, "data": {}})


def delete_result_folder(client_id, project_path, run):
    """Removes given result run folder and it's contents."""
    p = Path(project_path) / ".spinetoolbox" / "items" / "extract_results" / "output" / Path(run)
    print(f"Removing path: {p}")
    if not p.exists():
        return JsonResponse({"success": False, "error": f"Removing results failed. Path {p} doesn't exist"})
    try:
        shutil.rmtree(p)
    except OSError as e:
        return JsonResponse({"success": False, "error": f"Deleting result folder {p} failed. [OSError]: {e}"})
    return JsonResponse({"success": True, "data": {}})


def read_metadata(path):
    mp = os.path.join(path, METADATA_FILENAME)
    if not os.path.isfile(mp):
        return {}
    try:
        with open(mp, "r") as f:
            try:
                d = json.load(f)
            except json.JSONDecodeError as jde:
                print(f"[JSONDecodeError] reading file: {mp}: {jde}")
                return {}
    except OSError as e:
        print(f"[OSError] reading file: {mp}: {e}")
        return {}
    return d


def fetch_metadata(client_id, path):
    d = read_metadata(path)
    return JsonResponse({"success": True, "data": d})


def fetch_metadata_bulk(client_id, paths):
    d = dict()
    for path in paths:
        d[path] = read_metadata(path)
    return JsonResponse({"success": True, "data": d})


def save_metadata(client_id, path, metadata):
    if not path:
        return {"success": False, "error": "Missing project path."}
    if not isinstance(metadata, dict):
        return {"success": False, "error": "Metadata payload must be an object."}

    config_fpath = get_config_file_dir(client_id) / CONFIG_FILE
    if not is_path_inside_any_work_folder(str(config_fpath), path):
        return {"success": False, "error": "Refusing to write metadata outside work folders."}

    if not os.path.isdir(path):
        return {"success": False, "error": f"Project path does not exist: {path}"}

    meta_path = os.path.join(path, METADATA_FILENAME)
    try:
        with open(meta_path, "w", encoding="utf-8") as fh:
            json.dump(metadata, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError as e:
        return {"success": False, "error": f"[OSError] writing metadata file {meta_path}: {e}"}

    return {"success": True, "data": metadata}


@login_required
@csrf_protect
def upload_and_replace(request):
    """Receives a file uploaded from the browser and replaces the current file."""
    client_id = request.user.username
    file_data = request.FILES.get("file")
    file_path = request.POST.get("fpath")
    print(f"Replacing file :{file_path}")
    # Delete old file
    if os.path.exists(file_path):
        try:
            os.remove(file_path)
        except OSError as e:
            return JsonResponse({"success": False, "error": f"[OSError] Removing file {file_path} failed: {e}"})
    # Make new file
    try:
        with open(file_path, "wb+") as destination:
            for chunk in file_data.chunks():
                destination.write(chunk)
    except OSError as e:
        return JsonResponse({"success": False, "error": f"[OSError] when replacing file {file_path}: {e}"})
    return JsonResponse({"success": True, "data": {}})


def _validate_time_value_csv_bytes(content):
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {"success": False, "error": "CSV must be UTF-8 encoded."}

    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader if any(str(cell).strip() for cell in row)]

    if len(rows) < 2:
        return {"success": False, "error": "CSV must contain a header and at least one data row."}

    header = [cell.strip().lower() for cell in rows[0]]
    if header != ["time", "value"]:
        return {"success": False, "error": "CSV header must be exactly: time,value"}

    for row_number, row in enumerate(rows[1:], start=2):
        if len(row) != 2:
            return {"success": False, "error": f"CSV row {row_number} must contain exactly time and value."}
        if not row[0].strip():
            return {"success": False, "error": f"CSV row {row_number} has empty time."}
        try:
            float(row[1])
        except ValueError:
            return {"success": False, "error": f"CSV row {row_number} value must be numeric."}

    return {"success": True}


@login_required
@csrf_protect
def upload_input_csv(request):
    """Adds a time,value CSV file to a project's current_input folder."""
    client_id = request.user.username
    file_data = request.FILES.get("file")
    project_name = request.POST.get("project_name")
    category = request.POST.get("category", "")

    if not file_data:
        return JsonResponse({"success": False, "error": "Missing CSV file."})
    if not project_name:
        return JsonResponse({"success": False, "error": "Missing project name."})

    filename = os.path.basename(file_data.name)
    if filename != file_data.name or not filename.lower().endswith(".csv"):
        return JsonResponse({"success": False, "error": "Only plain .csv file names are allowed."})

    config_d = get_client_config(client_id)
    project_path = config_d.get("work_folders", {}).get(project_name)
    if not project_path:
        return JsonResponse({"success": False, "error": f"Unknown project: {project_name}"})

    current_input_dir = (Path(project_path) / "current_input").resolve()
    destination_dir = (current_input_dir / category).resolve()

    try:
        if os.path.commonpath([str(destination_dir), str(current_input_dir)]) != str(current_input_dir):
            return JsonResponse({"success": False, "error": "Invalid input data folder."})
    except ValueError:
        return JsonResponse({"success": False, "error": "Invalid input data folder."})

    if not destination_dir.exists() or not destination_dir.is_dir():
        return JsonResponse({"success": False, "error": f"Input data folder does not exist: {category or 'Basic'}"})

    destination = destination_dir / filename
    if destination.exists():
        return JsonResponse({"success": False, "error": f"File already exists: {filename}"})

    content = file_data.read()
    validation = _validate_time_value_csv_bytes(content)
    if not validation["success"]:
        return JsonResponse(validation)

    try:
        with open(destination, "wb") as fp:
            fp.write(content)
    except OSError as e:
        return JsonResponse({"success": False, "error": f"[OSError] when uploading CSV {filename}: {e}"})

    return JsonResponse({"success": True, "data": {"filename": filename, "folder": category}})


@login_required
@csrf_protect
def post(request, action):
    """Handles data posted by the frontend.
    Requires that the POST from frontend includes csrftoken cookie and
    'credentials: 'include'.
    Note: @csrf_protect decorator is needed for views that modify data (POST, PUT, DELETE)
    """
    client_id = request.user.username
    js = json.loads(request.body.decode("utf-8"))  # dict
    data = js["data"]
    if action == "make_work_folder":
        response = make_work_folder(client_id, data)
        return JsonResponse(response)
    elif action == "fetch_data":
        print(f"[{client_id}] fetching {data['full_path']}")
        response = fetch_data(data["full_path"])
        return JsonResponse(response)
    elif action == "execute":
        print(f"[{client_id}] executing {data['work_dir_name']}")
        return prepare_execution(client_id, data)
    elif action == "save_file":
        print(f"[{client_id}] saving {data['path']}")
        return JsonResponse(save_file(client_id, data["path"], data["filetype"], data["payloadData"], data["meta"]))
    elif action == "remove_work_folder":
        return JsonResponse(remove_work_folder(client_id, data["folder_name"]))
    elif action == "list_existing_work_folders":
        return JsonResponse(list_existing_work_folders(client_id))
    elif action == "add_existing_work_folder":
        return JsonResponse(add_existing_work_folder(client_id, data["name"], data["path"]))
    elif action == "fetch_input_db_data":
        if data["db_key"] == "scenario":
            print("Fetching scenarios")
            response = fetch_scenarios_from_input_db(client_id, data)
        else:
            print(f"Not implemented db_key:{data['db_key']}")
            response = JsonResponse({"success": False, "error": f"Fetching db_key {data['db_key']} not Implemented"})
        return response
    elif action == "add_scenario":
        print(f"Adding scenario {data['scenario_name']}")
        response = add_scenario(client_id, data["scenario_name"], data["work_folder"])
        return response
    elif action == "remove_scenario":
        print(f"Removing scenario {data['scenario_name']}")
        response = remove_scenario(client_id, data["scenario_name"], data["work_folder"])
        return response
    elif action == "list_results":
        project_name = data["project_name"]
        config = get_client_config(client_id)
        project_path = config["work_folders"].get(project_name)
        if not project_path:
            return JsonResponse({"success": False, "error": "Project not found"})
        results = list_results(project_path)
        return JsonResponse({"success": True, "data": results})
    elif action == "list_projects_with_results":
        projects = list_projects_with_results(client_id)
        return JsonResponse({"success": True, "data": projects})
    elif action == "delete_project":
        print(f"Deleting project {data['name']} path {data['path']}")
        response = delete_project(client_id, data["path"])
        return response
    elif action == "delete_result_folder":
        response = delete_result_folder(client_id, data["path"], data["run"])
        return response
    elif action == "purge_output_db":
        print(f"Purging output db for project {data['path']}")
        response = purge_output_db(client_id, data["path"])
        return response
    elif action == "fetch_metadata":
        print(f"Fetching metadata for project {data['path']}")
        response = fetch_metadata(client_id, data["path"])
        return response
    elif action == "fetch_metadata_bulk":
        print(f"Fetching metadata from paths: {data['paths']}")
        response = fetch_metadata_bulk(client_id, data["paths"])
        return response
    elif action == "save_metadata":
        print(f"Saving metadata for project {data['path']}")
        return JsonResponse(save_metadata(client_id, data["path"], data["metadata"]))
    else:
        print(f"Unknown action: {action}")
        return JsonResponse({"success": False, "error": f"No handler for action {action}"})


def prepare_execution(client_id, data):
    config = get_client_config(client_id)
    project_path = config["work_folders"][data["work_dir_name"]]
    if not os.path.exists(project_path):
        return JsonResponse({"success": False, "error": f"Path {project_path} does not exist"})
    job_id = str(uuid.uuid4())
    cache.set(
        job_id,
        {
            "path": project_path,
            "exec_items": data["executed_items"],
            "local": data["local_execution"],
            "scenarios": data["scenarios"]
        },
        timeout=300
    )
    return JsonResponse({"success": True, "data": {"job_id": job_id}})


def execute(request, job_id):

    def event_stream():
        proc = None
        last_sent = time.time()
        try:
            timeout = 5
            start = time.time()
            job = cache.get(job_id)
            while not job and time.time() - start < timeout:
                time.sleep(0.1)
                job = cache.get(job_id)
            if not job:
                cache.delete(job_id)
                yield f"event: error\ndata: Job {job_id} not ready after {timeout}s\n\n"
                return
            project_path = Path(job["path"]).resolve()
            scenarios = job["scenarios"]
            items_to_execute = job["exec_items"]
            exec_locally = job["local"]
            temp_dir, script_path = _make_solve_model_mod_script(scenarios)
            if exec_locally:
                args = [
                    PYTHON_EXECUTABLE,
                    "-u", "-m", "spinetoolbox",
                    "--mod-script", str(script_path),
                    "--execute-only", str(project_path),
                ]
            else:
                if not SERVER_CONFIG_PATH.exists():
                    cache.delete(job_id)
                    yield f"event: error\ndata: server_config.txt missing\n\n"
                    return
                args = [
                    PYTHON_EXECUTABLE,
                    "-u", "-m", "spinetoolbox",
                    "--execute-only",
                    "--execute-remotely", str(SERVER_CONFIG_PATH),
                    str(project_path),
                ]
            if items_to_execute:
                args += ["-s"] + items_to_execute
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            while True:
                line = proc.stdout.readline()
                if line:
                    line = line.rstrip()
                    last_sent = time.time()  # Reset heartbeat timer
                    if line.startswith("Executing") and line.endswith("finished"):
                        # This intercepts the 'Executing ... finished' output line and sends an event instead
                        parsed = line.removeprefix("Executing").removesuffix("finished").strip()
                        for prefix in ("Data Connection ", "Tool ", "Importer ", "Data Store ", "Merger "):
                            parsed = parsed.removeprefix(prefix)
                        yield f"event: item_finished\ndata: {parsed}\n\n"
                    elif line.startswith("Executing") and line.endswith("failed"):
                        # This intercepts the 'Executing ... failed' output line and sends an event instead
                        parsed = line.removeprefix("Executing").removesuffix("failed").strip()
                        for prefix in ("Data Connection ", "Tool ", "Importer ", "Data Store ", "Merger "):
                            parsed = parsed.removeprefix(prefix)
                        yield f"event: item_failed\ndata: {parsed}\n\n"
                    else:
                        yield f"data: {line}\n\n"
                else:
                    # Send heartbeat if silent for too long
                    now = time.time()
                    if now - last_sent > HEARTBEAT_INTERVAL:
                        yield ": heartbeat\n\n"
                        last_sent = now
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
            returncode = proc.wait()
            yield f"event: done\ndata: {returncode}\n\n"
        except GeneratorExit:
            # Client disconnected
            if proc and proc.poll() is None:
                proc.terminate()
            raise
        except Exception as e:
            if proc and proc.poll() is None:
                proc.terminate()
            yield f"event: error\ndata: Execution error: {e}\n\n"
        finally:
            cache.delete(job_id)

    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response

# def execute(request, job_id):
#
#     def event_stream():
#         timeout = 5
#         start = time.time()
#         job = cache.get(job_id)
#         while not job and time.time() - start < timeout:
#             time.sleep(0.1)
#             job = cache.get(job_id)
#         if not job:
#             cache.delete(job_id)
#             yield f"event: error\ndata: Execution failed. Job {job_id} not ready after {timeout}s.\n\n"
#             return
#         ppath = job["path"]
#         items_to_execute = job["exec_items"]
#         exec_locally = job["local"]
#         project_path = Path(ppath).resolve()
#         scenarios = job["scenarios"]
#         temp_dir, script_path = _make_solve_model_mod_script(scenarios)
#         print(f"Executing project {project_path} with scenarios {scenarios}")
#         # Check that server config file exists if executing remotely.
#         # TODO: These should be included in the execute request
#         if not exec_locally and not SERVER_CONFIG_PATH.exists():
#             cache.delete(job_id)
#             yield (f"event: error\ndata: Execution failed. Config file "
#                    f"(server_config.txt) for remote execution missing: {SERVER_CONFIG_PATH}\n\n")
#             return
#         if exec_locally:
#             args = [
#                 PYTHON_EXECUTABLE,
#                 "-u", "-m",
#                 "spinetoolbox",
#                 "--mod-script",
#                 str(script_path),
#                 "--execute-only",
#                 str(project_path),
#             ]
#         else:
#             args = [
#                 PYTHON_EXECUTABLE,
#                 "-u", "-m",
#                 "spinetoolbox",
#                 "--execute-only",
#                 "--execute-remotely", str(SERVER_CONFIG_PATH),
#                 str(project_path),
#             ]
#         item_args = [] if not items_to_execute else ["-s"] + items_to_execute
#         if item_args:
#             args += item_args
#         try:
#             proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
#             for line in iter(proc.stdout.readline, b""):
#                 line = line.decode("utf-8", "replace").strip()
#                 if line.startswith("Executing") and line.endswith("finished"):
#                     # This intercepts the 'Executing ... finished' output line and sends an event instead
#                     parsed_line = line.removeprefix("Executing").removesuffix("finished").strip()
#                     # Strip project item type
#                     parsed_line = parsed_line.removeprefix("Data Connection ")
#                     parsed_line = parsed_line.removeprefix("Tool ")
#                     parsed_line = parsed_line.removeprefix("Importer ")
#                     parsed_line = parsed_line.removeprefix("Data Store ")
#                     parsed_line = parsed_line.removeprefix("Merger ")
#                     yield f"event: item_finished\ndata: {parsed_line}\n\n"
#                 elif line.startswith("Executing") and line.endswith("failed"):
#                     # This intercepts the 'Executing ... failed' output line and sends an event instead
#                     parsed_line = line.removeprefix("Executing").removesuffix("failed").strip()
#                     # Strip project item type
#                     parsed_line = parsed_line.removeprefix("Data Connection ")
#                     parsed_line = parsed_line.removeprefix("Tool ")
#                     parsed_line = parsed_line.removeprefix("Importer ")
#                     parsed_line = parsed_line.removeprefix("Data Store ")
#                     parsed_line = parsed_line.removeprefix("Merger ")
#                     yield f"event: item_failed\ndata: {parsed_line}\n\n"
#                 else:
#                     yield f"data: {line}\n\n"
#             proc.stdout.close()
#             proc_retval = proc.wait()
#             cache.delete(job_id)
#             # Notify frontend that execution is done (send process exit code)
#             print("Execution finished")
#             yield f"event: done\ndata: {proc_retval}\n\n"
#         except OSError as e:
#             cache.delete(job_id)
#             print(f"Execution failed: [OSError]: {e}")
#             yield f"event: error\ndata: Execution error: [OSError]: {e}\n\n"
#
#     response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
#     response["Cache-Control"] = "no-cache"
#     return response


def _make_solve_model_mod_script(scenarios):
    """Writes project modification script for solve model to a temporary file.

    Args:
        scenarios (list of str): active scenario names

    Returns:
        tuple: temporary directory containing the script file and path to the file
    """
    quoted_scenarios = (f"'{s}'" for s in scenarios)
    template_path = Path(__file__).parent / "project_modification_script_template.py"
    with open(template_path) as template_file:
        template = template_file.read()
    script_contents = template.format(scenarios=", ".join(quoted_scenarios))
    temp_dir = TemporaryDirectory()  # pylint: disable=consider-using-with
    script_path = WORK_ROOT / _MOD_SCRIPT_NAME
    # TODO: Once this works reliably, we should create the mod_script.py into temp_dir
    # script_path = Path(temp_dir.name) / _MOD_SCRIPT_NAME
    with open(script_path, "w", encoding="utf-8") as script_file:
        script_file.write(script_contents)
    return temp_dir, script_path


def validate_input_data_path(p):
    if not os.path.exists(p):
        return {"success": False, "error": "Path does not exist"}
    if "modelspec.xlsx" in os.listdir(p):
        return {"success": True}
    return {"success": False, "error": "Path is not a valid SiteOpt Data path."}


def validate_project_path(p):
    if not os.path.exists(p):
        return {"success": False, "error": "Path does not exist"}
    if ".spinetoolbox" in os.listdir(p):
        return {"success": True}
    return {"success": False, "error": "Path does not contain a Spine Toolbox project."}


def make_work_folder(client_id, project_data):
    configs = get_client_config(client_id) or {}
    config_fpath = get_config_file_dir(client_id) / CONFIG_FILE
    # Get input data path based on project type
    if "dokken" in project_data.keys():
        project_type = "dokken"
        print(f"[{client_id}] creating Dokken project")
        idp = get_dokken_data_path()
        project_name = project_data["dokken"]
    elif "dokken_light" in project_data.keys():
        project_type = "dokken_light"
        print(f"[{client_id}] creating Dokken Light project")
        idp = get_dokken_light_data_path()
        project_name = project_data["dokken_light"]
    elif "example" in project_data.keys():
        project_type = "example"
        print(f"[{client_id}] creating Example model project")
        idp = get_example_input_data_path()
        project_name = project_data["example"]
    else:
        print(f"[{client_id}] Creating project failed. Unknown project type. keys: {project_data.keys()}")
        return {"success": False, "error": "Creating project failed"}
    pdp = get_project_data_path()
    if not validate_input_data_path(idp)["success"]:
        return {"success": False, "error": f"Bundled input data is invalid: '{idp}'"}
    if not validate_project_path(pdp)["success"]:
        return {"success": False, "error": f"Bundled project data is invalid: '{pdp}'"}
    client_root = Path(get_client_work_root(client_id))
    work_dir = (client_root / project_name).resolve()
    meta = make_metadata(project_name, project_type, str(work_dir))

    print(f"Creating project {work_dir}")
    try:
        make_dir(str(work_dir))
        ignored = (".git", ".idea", ".venv", ".gitignore", ".gitkeep", "*.md", "*.png", "*.yaml", "*.yml", "*.css", ".github", "docs")
        shutil.copytree(pdp, str(work_dir), dirs_exist_ok=True, ignore=shutil.ignore_patterns(*ignored))
        shutil.copytree(idp, str(work_dir / "current_input"), dirs_exist_ok=True, ignore=shutil.ignore_patterns(*ignored))
    except OSError as e:
        return {"success": False, "error": f"[OSError] [{e}] Creating work dir failed"}
    work_folders = configs["work_folders"]
    if project_name not in work_folders:
        work_folders[project_name] = str(work_dir)
    # Write metadata file to project dir
    meta_path = os.path.join(str(work_dir), METADATA_FILENAME)
    try:
        with open(meta_path, "w") as f:
            json.dump(meta, f)
    except OSError as e:
        print(f"[OSError] writing file {meta_path}: {e}")
    edit_config_file(config_fpath, {"work_folders": work_folders})
    return {"success": True, "data": {}}


def make_metadata(project_name, project_type, project_path):
    """Returns some metadata for new projects."""
    meta = dict()
    meta["name"] = project_name
    meta["model"] = project_type
    meta["path"] = project_path
    # Get current submodule commit SHA's
    # git rev-parse HEAD:./siteopt_data
    siteopt_toolbox_commit = subprocess.run(
        ["git", "rev-parse", "HEAD:./siteopt_toolbox"],
        capture_output=True,
        text=True).stdout
    siteopt_data_commit = subprocess.run(
        ["git", "rev-parse", "HEAD:./siteopt_data"],
        capture_output=True,
        text=True).stdout
    meta["siteopt_toolbox"] = siteopt_toolbox_commit.strip()
    meta["siteopt_data"] = siteopt_data_commit.strip()
    d = datetime.datetime.now()
    date_str = f"{d.day}.{d.month}.{d.year}:{d.hour}.{d.minute}"
    meta["created"] = date_str
    return meta


@login_required
def fetch_current_input_folder(request, folder_name):
    """Returns the files under current_input folder of a given folder (project) name.
    The returned list format is such that it can be used directly in a frontend Toolbar template.
    """
    client_id = request.user.username
    config_d = get_client_config(client_id)
    work_folders_dict = config_d.get("work_folders", {})
    p = work_folders_dict.get(folder_name)
    if not os.path.exists(p):
        return JsonResponse({"success": False, "error": f"Project folder {p} does not exist"})
    input_path = os.path.join(p, "current_input")
    # folders = ["", "connections", "demand", "nodes", "other_units", "production", "representative_periods", "storages"]
    folders = [f for f in os.listdir(input_path) if os.path.isdir(os.path.join(input_path, f))]
    folders = [""] + folders  # Add root folder
    categories = []
    # categories: [{name: "Basic", value: "", options: [{label: scenarios.xlsx, value: scenarios.xlsx}, {}]}, ...]
    for folder in folders:
        entry = {}
        p = os.path.join(input_path, folder)
        if not folder:
            entry["name"] = "Basic"
            entry["value"] = ""
        else:
            entry["name"] = folder.replace("_", " ").capitalize()
            entry["value"] = folder
        entry["options"] = []
        for filename in os.listdir(p):
            if os.path.isfile(os.path.join(p, filename)):
                entry["options"].append({"label": filename, "value": filename})
        categories.append(entry)
    return JsonResponse({"success": True, "data": categories})


def fetch_data(fpath):
    if not os.path.exists(fpath):
        return {"success": False, "error": f"{fpath} does not exist"}
    if fpath.endswith(".xlsx"):
        wb = openpyxl.load_workbook(fpath)
        data = read_excel_as_json(wb)
        return {"success": True, "data": data}
    elif fpath.endswith(".csv"):
        data = read_csv_as_json(fpath)
        return {"success": True, "data": data}
    elif fpath.endswith(".json"):
        try:
            with open(fpath, "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            return {"success": True, "data": {"filetype": "json", "data": obj}}
        except json.JSONDecodeError as e:
            return {"success": False, "error": f"Invalid JSON: {e}"}
        except OSError as e:
            return {"success": False, "error": f"[OSError] {e}"}
    elif fpath.endswith(".md"):
        try:
            with open(fpath, "r", encoding="utf-8") as fh:
                text = fh.read()
            return {"success": True, "data": {"filetype": "md", "data": {"text": text}}}
        except OSError as e:
            return {"success": False, "error": f"[OSError] {e}"}
    else:
        _, ext = os.path.splitext(fpath)
        return {"success": False, "error": f"Reading files with extension '{ext}' not implemented"}


def read_excel_as_json(wb):
    """
    Return:
    {
      "filetype": "xlsx",
      "data": {
        "Sheet1": {
          "columns": [...],
          "rows": [ {col: val, ...}, ... ],
          "validationsByColumn": { "Status": ["A","B"], ... }
        },
        ...
      }
    }
    Assumes row 1 is header.
    """
    out = {"filetype": "xlsx", "data": {}}

    for sheet in wb.worksheets:
        if sheet.sheet_state == "hidden":
            # Skip hidden sheets
            continue
        max_col = sheet.max_column
        max_row = sheet.max_row

        # Read header row
        columns = []
        for c in range(1, max_col + 1):
            v = sheet.cell(row=1, column=c).value
            columns.append("" if v is None else str(v))

        # Build rows (row 2..max_row)
        rows = []
        for r in range(2, max_row + 1):
            row_obj = {}
            for c, col_name in enumerate(columns, start=1):
                row_obj[col_name] = sheet.cell(row=r, column=c).value
            rows.append(row_obj)

        validations_by_column = _extract_validations_by_column(wb, sheet, columns)

        out["data"][sheet.title] = {
            "columns": columns,
            "rows": rows,
            "validationsByColumn": validations_by_column,
        }

    return out


def read_csv_as_json(p):
    with open(p, newline="", encoding="utf-8") as fp:
        reader = csv.DictReader(fp)
        rows = list(reader)
        cols = reader.fieldnames or []
    return {"filetype": "csv", "data": {"columns": cols, "rows": rows}}


def make_dir(p):
    """Creates a directory if it doesn't exist.

    Args:
        p: Absolute path to wanted dir

    Raises:
        OSError if operation failed.
    """
    os.makedirs(p, exist_ok=True)


def make_config_file(p):
    """Creates a dummy config file.

    Args:
        p (str): Full path to config file
    """
    d = {"input_data_path": get_dokken_data_path(),
         "project_data_path": get_project_data_path(),
         "work_folders": {}}
    with open(p, "w") as fp:
        json.dump(d, fp, indent=4)


def edit_config_file(p, new_key_value):
    print(f"new_key_value:{new_key_value}")
    config_d = read_config_file(p)
    config_d.update(new_key_value)
    with open(p, "w") as fp:
        json.dump(config_d, fp, indent=4)


def read_config_file(p):
    """Reads a file from given path and returns the contents as a dict.

    Args:
        p (str): Full path to config file
    """
    try:
        with open(p, "r") as fh:
            try:
                config_dict = json.load(fh)
            except json.decoder.JSONDecodeError:
                print(f"[JSONDecodeError] in config file {p}. Invalid JSON, maybe?")
                return {}
    except OSError:
        print(f"[OSError] Config file {p} missing, maybe?")
        return {}
    return config_dict


def is_path_inside_any_work_folder(config_fpath: str, target_path: str) -> bool:
    cfg = read_config_file(config_fpath)
    work_folders = cfg.get("work_folders", {})
    target = os.path.abspath(target_path)

    for wf in work_folders.values():
        wf_abs = os.path.abspath(wf)
        try:
            common = os.path.commonpath([target, wf_abs])
        except ValueError:
            continue
        if common == wf_abs:
            return True
    return False


def _save_md(fpath: str, data, meta: dict):
    # data can be either raw string or {"text": "..."} – allow both for flexibility
    if isinstance(data, dict):
        text = data.get("text", "")
    else:
        text = "" if data is None else str(data)

    if not fpath.endswith(".md"):
        return {"success": False, "error": "Not a .md file."}

    with open(fpath, "w", encoding="utf-8", newline="\n") as fp:
        fp.write(text)

    return {"success": True}


def _save_csv(fpath: str, data, meta: dict):
    if not isinstance(data, list):
        return {"success": False, "error": "csv save expects a list of row objects."}
    if len(data) == 0:
        return {"success": False, "error": "No data to save."}

    columns = meta.get("columns")
    if not columns:
        cols_set = set()
        for row in data:
            if isinstance(row, dict):
                cols_set.update(row.keys())
        columns = list(cols_set)

    with open(fpath, "w", newline="", encoding="utf-8") as fp:
        writer = csv.DictWriter(fp, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in data:
            if not isinstance(row, dict):
                return {"success": False, "error": "Each CSV row must be an object/dict."}
            writer.writerow({c: row.get(c, "") for c in columns})

    return {"success": True}


def _save_json(fpath: str, data, meta: dict):
    if not fpath.endswith(".json"):
        return {"success": False, "error": "Not a .json file."}
    obj = None

    if isinstance(data, dict) and "text" in data:
        try:
            obj = json.loads(data["text"])
        except json.JSONDecodeError as e:
            return {"success": False, "error": f"Invalid JSON: {e}"}
    else:
        obj = data

    try:
        with open(fpath, "w", encoding="utf-8", newline="\n") as fp:
            json.dump(obj, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
        return {"success": True}
    except TypeError as e:
        return {"success": False, "error": f"JSON is not serializable: {e}"}


def _save_xlsx(fpath: str, data, meta: dict):
    """
    Expects:
      data = dictionary containing the whole workbook
      meta = {"sheet": "SheetName", "columns": ["A","B",...]}
    """
    if not fpath.endswith(".xlsx"):
        return {"success": False, "error": "Not an .xlsx file."}
    if not isinstance(data, dict):
        return {"success": False, "error": "xlsx save expects a dictionary containing sheets and wb data."}
    wb = openpyxl.load_workbook(fpath)
    # Loop all sheets
    for sheet_name in data.keys():
        if sheet_name not in wb.sheetnames:
            print(f"Sheet {sheet_name} not found in wb {fpath}. Skipping...")
            continue
        ws = wb[sheet_name]
        columns = data[sheet_name]["columns"]
        rows = data[sheet_name]["rows"]
        # print(f"Processing sheet {sheet_name}. Columns: {columns}")
        # print(f"rows:{rows}")
        ws.delete_rows(1, ws.max_row)
        # Make header
        for c, col in enumerate(columns, start=1):
            ws.cell(row=1, column=c, value=col)
        # Add rows
        for r_i, row in enumerate(rows, start=2):
            if not isinstance(row, dict):
                return {"success": False, "error": "Each XLSX row must be an object/dict."}
            for c_i, col in enumerate(columns, start=1):
                ws.cell(row=r_i, column=c_i, value=row.get(col, ""))
    # Save workbook
    wb.save(fpath)
    return {"success": True}


def save_file(client_id: str, fpath: str, filetype: str, data, meta: dict):
    if not fpath or not filetype:
        return {"success": False, "error": "Missing 'path' or 'filetype'."}
    config_fpath = get_config_file_dir(client_id) / CONFIG_FILE
    if not is_path_inside_any_work_folder(str(config_fpath), fpath):
        return {"success": False, "error": "Refusing to write outside work folders."}

    if not os.path.exists(fpath):
        return {"success": False, "error": f"File does not exist: {fpath}"}

    save_handlers = {
        "md": _save_md,
        "json": _save_json,
        "csv": _save_csv,
        "xlsx": _save_xlsx,
    }

    handler = save_handlers.get(filetype)
    if not handler:
        return {"success": False, "error": f"Saving not implemented for '{filetype}'."}

    try:
        return handler(fpath, data, meta)
    except OSError as e:
        return {"success": False, "error": f"[OSError] {e}"}
    except Exception as e:
        return {"success": False, "error": f"[Error] {e}"}


@login_required
def file_events(request):
    client_id = request.user.username
    user_directory = get_client_work_root(client_id)

    def event_stream():
        client = get_redis_client()
        pubsub = client.pubsub()
        try:
            pubsub.subscribe(CHANNEL)
            yield ": connected\n\n"
            while True:
                message = pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=15,
                )
                if message is None:
                    yield ": keepalive\n\n"
                    continue
                event = json.loads(message["data"])
                changed_directory = Path(event["path"]).resolve()
                if not changed_directory.is_relative_to(user_directory):
                    continue
                yield (
                    "event: directory_changed\n"
                    f"data: {json.dumps(event)}\n\n"
                )
        finally:
            pubsub.close()
            client.close()
    response = StreamingHttpResponse(
        event_stream(),
        content_type="text/event-stream",
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


def _parse_list_formula(formula1):
    """
    Returns either:
      - list[str] for explicit lists: '"A,B,C"'
      - {"range": "Sheet2!$A$1:$A$5"} for range-based lists: "=Sheet2!$A$1:$A$5"
      - None if not recognized
    """
    if not formula1:
        return None

    f = str(formula1).strip()

    if f.startswith('"') and f.endswith('"'):
        inner = f[1:-1]
        sep = "," if "," in inner else ";"
        return [x.strip() for x in inner.split(sep) if x.strip()]

    if f.startswith("="):
        return {"range": f[1:]}

    return None


def _resolve_range_list(wb, range_expr):
    """
    range_expr examples:
      Sheet2!$A$1:$A$5
      'Sheet 2'!$A$1:$A$5
    Returns list[str] or None.
    """
    if "!" not in range_expr:
        return None

    sheet_part, addr = range_expr.split("!", 1)
    sheet_name = sheet_part.strip("'").strip()

    if sheet_name not in wb.sheetnames:
        return None

    ws2 = wb[sheet_name]
    values = []

    try:
        cells = ws2[addr]
    except Exception:
        return None

    for row in cells:
        for cell in row:
            v = cell.value
            if v is None:
                continue
            s = str(v).strip()
            if s != "":
                values.append(s)

    out = []
    seen = set()
    for x in values:
        if x not in seen:
            out.append(x)
            seen.add(x)
    return out


def _extract_validations_by_column(wb, ws, columns):
    """
    Builds:
      { "ColumnHeader": ["opt1","opt2",...], ... }
    Only handles dv.type == "list" for now (dropdowns).
    Works best when validation applies to an entire column range.
    """
    validations = {}

    dvs = getattr(ws, "data_validations", None)
    if not dvs or not getattr(dvs, "dataValidation", None):
        return validations

    def header_for_col_index(ci):
        if 1 <= ci <= len(columns):
            return columns[ci - 1]
        return None

    for dv in dvs.dataValidation:
        if getattr(dv, "type", None) != "list":
            continue

        parsed = _parse_list_formula(getattr(dv, "formula1", None))
        options = None

        if isinstance(parsed, list):
            options = parsed
        elif isinstance(parsed, dict) and "range" in parsed:
            options = _resolve_range_list(wb, parsed["range"])

        if not options:
            continue

        for cell_range in dv.sqref.ranges:
            min_col, min_row, max_col, max_row = range_boundaries(str(cell_range))

            for col_idx in range(min_col, max_col + 1):
                header = header_for_col_index(col_idx)
                if not header:
                    continue

                if header not in validations:
                    validations[header] = options

    return validations
