"""QRMI backed vendor sessions.

QRMI is itself vendor agnostic, so one implementation covers every resource
type it supports. acquire maps onto open_session and release onto
close_session, which is the scout lifecycle exactly.

QRMI reads its own configuration from the environment, and every variable is
prefixed with the resource id, so the api key for ibm_kingston is

    ibm_kingston_QRMI_IBM_QCS_IAM_APIKEY   (QRS on qrmi installs that predate
                                            IBM's quantum-compute-service name)

Credentials stay in the user environment. We only ever check that a variable is
set and report its name, never its value.

qrmi is optional and needs python 3.11 or newer. The module imports without
it and the backend refuses to construct.
"""

import json
import os
import time

from .base import Backend, BackendError, Signals, truthy, tuning

try:
    from qrmi import Payload, QuantumResource, ResourceType, TaskStatus
except ImportError:
    Payload = QuantumResource = ResourceType = TaskStatus = None

# only the warmup task needs qiskit
try:
    from qiskit import QuantumCircuit, qasm3
except ImportError:
    QuantumCircuit = qasm3 = None

# IBM renamed the qiskit runtime service to the quantum compute service, and
# qrmi renamed with it: the ResourceType attribute IBMQiskitRuntimeService
# became IBMQuantumComputeService, the type string qiskit-runtime-service
# became ibm-quantum-compute-service, and every _QRMI_IBM_QRS_* environment
# suffix became _QRMI_IBM_QCS_*. Which naming is installed is read off
# ResourceType, both type strings stay accepted, and the env suffixes are
# built to match the install - an operator's exports have to be the ones the
# installed qrmi actually reads, so no cross-spelling is accepted there.
RUNTIME_TYPES = ("qiskit-runtime-service", "ibm-quantum-compute-service")

# type strings QRMI itself uses in qrmi_config.json and in QRMI_JOB_QPU_TYPES,
# mapped to candidate ResourceType attributes, tried in order
RESOURCE_TYPES = {
    "qiskit-runtime-service": (
        "IBMQuantumComputeService",
        "IBMQiskitRuntimeService",
    ),
    "ibm-quantum-compute-service": (
        "IBMQuantumComputeService",
        "IBMQiskitRuntimeService",
    ),
    "ibm-quantum-system": ("IBMQuantumSystem",),
    "pasqal-cloud": ("PasqalCloud",),
    "pasqal-local": ("PasqalLocal",),
    "iqm-server": ("IQMServer",),
    "alice-bob-felis": ("AliceBobFelis",),
}


def runtime_infix():
    """QRS or QCS: the spelling the installed qrmi reads its runtime-service
    environment variables under, or None when qrmi is not installed and the
    spelling cannot be known."""
    if ResourceType is None:
        return None
    if hasattr(ResourceType, "IBMQiskitRuntimeService"):
        return "QRS"
    return "QCS"


# suffixes QRMI requires per type, from its sources. Each one is looked up
# as <resource_id><suffix>. The runtime service's live in suffix_sets, where
# the QRS/QCS spelling follows the install.
REQUIRED_ENV = {
    "ibm-quantum-system": (
        "_QRMI_IBM_QS_ENDPOINT",
        "_QRMI_IBM_QS_IAM_ENDPOINT",
        "_QRMI_IBM_QS_IAM_APIKEY",
        "_QRMI_IBM_QS_SERVICE_CRN",
    ),
    "iqm-server": (
        "_QRMI_IQM_ISA_ENDPOINT",
        "_QRMI_IQM_ISA_TOKEN",
    ),
    "pasqal-cloud": (),
    "pasqal-local": (),
    "alice-bob-felis": (),
}


def suffix_sets(rtype):
    """One group of accepted suffixes per variable the type needs.

    With qrmi installed each group is the single spelling that install
    reads. Without it either spelling counts - what the user then needs is
    'pip install qrmi', not a complaint about variables a different spelling
    would have satisfied - and messages prefer the modern QCS name."""
    if rtype not in RUNTIME_TYPES:
        return tuple((s,) for s in REQUIRED_ENV.get(rtype, ()))
    infix = runtime_infix()
    infixes = (infix,) if infix else ("QCS", "QRS")
    return tuple(
        tuple("_QRMI_IBM_{}_{}".format(i, k) for i in infixes)
        for k in ("ENDPOINT", "IAM_ENDPOINT", "IAM_APIKEY", "SERVICE_CRN")
    )


def required_env(rtype):
    """The env suffixes this type needs, one preferred spelling each."""
    return tuple(group[0] for group in suffix_sets(rtype))


def resource_type(name):
    """Return the QRMI ResourceType for a type string like ibm-quantum-system."""
    if ResourceType is None:
        raise BackendError("qrmi is not installed, pip install 'qrmi[ibm]'")
    candidates = RESOURCE_TYPES.get(name, (name,))
    for attr in candidates:
        if hasattr(ResourceType, attr):
            return getattr(ResourceType, attr)
    known = ", ".join(sorted(RESOURCE_TYPES))
    raise ValueError(
        "unknown QRMI resource type {} (the installed qrmi has none of {}), "
        "expected one of {}".format(name, ", ".join(candidates), known)
    )


def resources_in_environment(rtype):
    """Return the resource ids that have credentials set for this type.

    QRMI prefixes every variable with the resource id, so the ids can be read
    back out of the environment rather than being configured twice.
    """
    groups = suffix_sets(rtype)
    if not groups:
        return []
    found = set()
    for suffix in groups[0]:
        found.update(k[: -len(suffix)] for k in os.environ if k.endswith(suffix))
    return sorted(found)


# IBM bills the two session modes differently. A dedicated session is billed
# for wall clock from its first task until it closes, idle gaps included. A
# batch session is billed for time on the hardware only. QRMI's own default
# is dedicated, and a scout that waits even a minute between its warmup and
# the classical job's circuit pays for that minute. So batch is the default
# here, and dedicated is something an operator asks for.
SESSION_MODES = ("batch", "dedicated")


def session_mode(resource, rtype):
    """Set the session mode for this resource and return it. An explicit
    <resource>_QRMI_IBM_<QRS|QCS>_SESSION_MODE wins, then
    FLUX_QUANTUM_IBM_SESSION_MODE, then batch. Only the runtime service type
    has modes, and QRMI's own default is dedicated, so this is always
    exported before acquire."""
    if rtype not in RUNTIME_TYPES:
        return None
    name = "{}_QRMI_IBM_{}_SESSION_MODE".format(resource, runtime_infix() or "QCS")
    mode = (os.environ.get(name) or tuning("ibm_session_mode") or "batch").lower()
    if mode not in SESSION_MODES:
        raise ValueError(
            "{}: session mode must be batch or dedicated, not {}".format(resource, mode)
        )
    os.environ[name] = mode
    return mode


def missing_env(resource, rtype):
    """Return the variables this resource still needs, one preferred
    spelling per missing variable."""
    return [
        group[0]
        for group in suffix_sets(rtype)
        if not any(os.environ.get(resource + s) for s in group)
    ]


from ..keys import ACQUISITION_TOKEN  # noqa: E402,F401


def warmup_payload(shots=1):
    """Smallest valid sampler input, one qubit measured once.

    Shape copied from the QRMI sampler in qrmi/primitives/base_sampler.py, and
    qiskit generates the qasm3 so we are not hand writing a circuit. A measure
    only circuit needs no basis gate translation, so it is ISA valid anywhere.
    """
    if QuantumCircuit is None:
        raise RuntimeError(
            "qiskit is needed to build the warmup task. Install it with "
            "pip install 'qrmi[ibm]', or export FLUX_QUANTUM_IBM_SKIP_WARMUP=1 to "
            "release without confirming priority"
        )

    qc = QuantumCircuit(1, 1)
    qc.measure(0, 0)
    qasm = qasm3.dumps(qc, disable_constants=True, allow_aliasing=True)
    return {
        "pubs": [[qasm, None, shots]],
        "shots": shots,
        "options": {},
        "version": 2,
        "support_qiskit": True,
    }


def explain_acquire_failure(error, resource, rtype):
    """Turn a QRMI acquire error into something a user can act on.

    QRMI raises with the HTTP status in the message, so the status is what we
    match on.
    """
    text = str(error)
    if "403" in text or "Forbidden" in text:
        return (
            "{r}: not allowed to open a session on {t}. IBM only permits "
            "sessions on plans that support them, such as Premium. On an Open "
            "or Pay As You Go plan you can submit tasks but not hold a "
            "session, so there is nothing for the scout to co-allocate.\n"
            "  export FLUX_QUANTUM_IBM_TYPE=ibm-quantum-system if you have direct "
            "access, or --quantum-vendor mock to test the pipeline.\n"
            "  QRMI said: {e}".format(r=resource, t=rtype, e=text)
        )
    if "401" in text or "Unauthorized" in text or "Token renewal failed" in text:
        return (
            "{r}: credentials rejected. Check {r}_QRMI_IBM_{i}_IAM_APIKEY and "
            "{r}_QRMI_IBM_{i}_SERVICE_CRN.\n  QRMI said: {e}".format(
                r=resource, i=runtime_infix() or "QCS", e=text
            )
        )
    if "Invalid session mode" in text:
        return "{r}: bad {r}_QRMI_IBM_{i}_SESSION_MODE. QRMI said: {e}".format(
            r=resource, i=runtime_infix() or "QCS", e=text
        )
    if "404" in text:
        return "{r}: no such resource on {t}. QRMI said: {e}".format(
            r=resource, t=rtype, e=text
        )
    return "{r}: could not acquire on {t}: {e}".format(r=resource, t=rtype, e=text)


class QRMIBackend(Backend):
    """Shared implementation for any vendor reachable through QRMI.

    A vendor subclass sets name and default_type. Everything else, including
    the option names, comes from name so the options stay namespaced.
    """

    # QRMI type string used when the user does not pass one
    default_type = None

    def __init__(self):
        # The resource id is only known once the submit options are parsed,
        # so this checks that at least one resource of the default type is
        # fully configured. open_session checks the one actually chosen.
        found = resources_in_environment(self.default_type)
        if not found:
            wanted = ", ".join(
                "<resource>" + s for s in required_env(self.default_type)
            )
            raise BackendError(
                "{}: no QRMI credentials in the environment, set {}".format(
                    self.name, wanted
                )
            )
        incomplete = {r: missing_env(r, self.default_type) for r in found}
        usable = [r for r, m in incomplete.items() if not m]
        if not usable:
            r = found[0]
            raise BackendError(
                "{}: {} is missing {}".format(
                    self.name, r, ", ".join(r + s for s in incomplete[r])
                )
            )
        self.credential_note = "{}: credentials present for {}".format(
            self.name, " ".join(usable)
        )
        if QuantumResource is None:
            raise BackendError(
                "{}: qrmi is not installed, pip install 'qrmi[ibm]' "
                "(needs python 3.11 or newer)".format(self.name)
            )
        self._resource = None
        self._lock = None

    def scout_options(self, common):
        """QRMI's terms. The device is the resource id, and the type, the
        readiness wait and the warm-up are operator tuning:

            FLUX_QUANTUM_<VENDOR>_TYPE           resource type
            FLUX_QUANTUM_<VENDOR>_READY_TIMEOUT  seconds for the resource to
                                                 report accessible, 120
            FLUX_QUANTUM_<VENDOR>_SKIP_WARMUP    release as soon as the
                                                 session opens, no priority
                                                 confirmed
        """
        self.check_hold(common.get("hold"))
        rtype = tuning(self.name + "_type") or self.default_type
        resource = common.get("device")
        if not resource:
            # only one resource configured in the environment is unambiguous
            found = resources_in_environment(rtype)
            if len(found) == 1:
                resource = found[0]
        return {
            "resource": resource,
            "type": rtype,
            "ready_timeout": float(tuning(self.name + "_ready_timeout", 120)),
            "skip_warmup": truthy(tuning(self.name + "_skip_warmup")),
            "warmup_timeout": float(common.get("wait") or 0),
            "dry_run": bool(common.get("dry_run")),
        }

    @classmethod
    def missing_job_environment(cls, env):
        """The job environment names its resources in QRMI_JOB_QPU_RESOURCES
        and their types in QRMI_JOB_QPU_TYPES, so the variables each one needs
        can be checked there. No resource named means nothing to check, and
        open_session will say so."""
        resources = [r for r in env.get("QRMI_JOB_QPU_RESOURCES", "").split(",") if r]
        types = [t for t in env.get("QRMI_JOB_QPU_TYPES", "").split(",") if t]
        missing = []
        for i, resource in enumerate(resources):
            rtype = types[i] if i < len(types) else cls.default_type
            missing += [
                resource + group[0]
                for group in suffix_sets(rtype)
                if not any(env.get(resource + s) for s in group)
            ]
        return missing

    def job_environment(self, options):
        """Tell the classical job which QPU it has, the same way the Slurm and
        LSF plugins do, so user code can call get_job_qpu_resources_and_types
        without knowing which workload manager it is running under."""
        if not options.get("resource"):
            return {}
        return {
            "QRMI_JOB_QPU_RESOURCES": options["resource"],
            "QRMI_JOB_QPU_TYPES": options.get("type") or self.default_type,
        }

    def open_session(self, options):
        resource = options.get("resource")
        rtype = options.get("type") or self.default_type
        if not resource:
            raise ValueError(
                "{}: no QRMI resource id. Pass --quantum-device or export "
                "the credentials for exactly one resource".format(self.name)
            )
        missing = missing_env(resource, rtype)
        if missing:
            raise ValueError(
                "{}: {} is missing {}".format(
                    self.name, resource, ", ".join(resource + s for s in missing)
                )
            )
        mode = session_mode(resource, rtype)
        if mode:
            print(
                "{}: session mode {}, {}".format(
                    self.name,
                    mode,
                    (
                        "billed for time on the hardware only"
                        if mode == "batch"
                        else "billed for wall clock until closed, idle time included"
                    ),
                )
            )
        self._resource = QuantumResource(resource, resource_type(rtype))
        print("{}: acquiring a session on {} ({})".format(self.name, resource, rtype))
        try:
            self._lock = self._resource.acquire()
        except Exception as e:
            self._resource = None
            raise RuntimeError(explain_acquire_failure(e, resource, rtype))
        print("{}: acquired session {}".format(self.name, self._lock))

        # Hold nothing we cannot use. If the resource never becomes usable,
        # give the session back rather than letting the classical job start.
        ready, why = self.wait_until_ready(float(options.get("ready_timeout") or 0))
        if not ready:
            self.close_session()
            raise RuntimeError(
                "{}: acquired a session but {} did not become usable: {}".format(
                    self.name, resource, why
                )
            )

        return str(self._lock)

    def wait_until_ready(self, timeout=0.0, interval=5.0, sleep=time.sleep):
        """Poll until the resource reports itself accessible.

        Returns (ready, reason). timeout of 0 skips the wait.

        This is as far as QRMI lets us check. is_accessible reads the backend
        status, so it tells us the backend is online and taking work. QRMI does
        not expose session state or queue position to python, so it is not proof
        that our session has been activated.
        """
        if timeout <= 0 or self._resource is None:
            return True, "not checked"
        deadline = time.time() + timeout
        last = "no response"
        while True:
            try:
                if self._resource.is_accessible():
                    return True, "accessible"
                last = "not accepting work"
            except Exception as e:
                last = str(e)
            if time.time() + interval >= deadline:
                return False, last
            sleep(interval)

    def wait_for_priority(self, options=None, interval=5.0, sleep=time.sleep, shots=1):
        """Submit a one shot task and wait for it to leave the queue.

        An IBM session activates when its first task reaches the head of the
        queue, and later tasks in the session inherit that priority, so a task
        that has started running is the signal that we actually hold the QPU.
        This is the only check available that means priority rather than just
        reachability.

        Returns (ok, reason). A timeout of 0 waits as long as the scout job is
        allowed to live.
        """
        options = options or {}
        if options.get("skip_warmup"):
            return True, "warmup skipped, priority unconfirmed"
        timeout = float(options.get("warmup_timeout") or 0)
        payload = Payload.QiskitPrimitive(
            input=json.dumps(warmup_payload(shots)), program_id="sampler"
        )
        task = self._resource.task_start(payload)
        print(
            "{}: warmup task {} submitted, waiting for it to run".format(
                self.name, task
            ),
            flush=True,
        )
        started = time.time()
        deadline = started + timeout if timeout > 0 else None
        last_status, last_report = None, started
        while True:
            status = self._resource.task_status(task)
            # say something while queued, so an attached terminal sees life
            if status != last_status or time.time() - last_report >= 30:
                print(
                    "{}: warmup task {} is {} after {:.0f}s".format(
                        self.name, task, status, time.time() - started
                    ),
                    flush=True,
                )
                last_status, last_report = status, time.time()
            if status in (TaskStatus.Running, TaskStatus.Completed):
                return True, "warmup task {} is {}".format(task, status)
            if status in (TaskStatus.Failed, TaskStatus.Cancelled):
                return False, "warmup task {} is {}".format(task, status)
            if deadline is not None and time.time() + interval >= deadline:
                try:
                    self._resource.task_stop(task)
                except Exception:
                    pass
                return False, "still queued after {}s".format(timeout)
            sleep(interval)

    def close_session(self, session=None):
        if self._resource is not None and self._lock is not None:
            self._resource.release(self._lock)
        self._resource = None
        self._lock = None

    def probe(self):
        """Ask QRMI whether the resource is reachable.

        Only possible when exactly one resource is configured, since the
        selector runs before the submit options are parsed. Otherwise report
        available and let the scout find out for real.
        """
        found = [
            r
            for r in resources_in_environment(self.default_type)
            if not missing_env(r, self.default_type)
        ]
        if len(found) != 1:
            return Signals(available=bool(found), detail={"resources": found})
        try:
            qr = QuantumResource(found[0], resource_type(self.default_type))
            return Signals(
                available=bool(qr.is_accessible()), detail={"resource": found[0]}
            )
        except Exception as e:
            return Signals(available=False, detail={"error": str(e)})
