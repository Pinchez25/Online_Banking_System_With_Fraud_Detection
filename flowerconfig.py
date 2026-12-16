address = "127.0.0.1"
port = 5555

enable_events = True
read_only = True
natural_time = True
inspect_timeout = 5000.0
max_tasks = 10000
purge_offline_workers = 3600
tasks_columns = "name,uuid,state,received,runtime,worker,retries"


def format_task(task):
    for field in ("args", "kwargs", "result", "exception"):
        if hasattr(task, field):
            setattr(task, field, "[redacted]")
    return task
