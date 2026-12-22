"""
Adaption of WorkerInterface to uppsala cage 2.
"""

import logging
import traceback
from datetime import datetime
from typing import Callable, Optional, NamedTuple, Dict, Any, Tuple
from random import randint
from pathlib import Path

from laborchestrator.database_integration import StatusDBInterface
from laborchestrator.logging_manager import StandardLogger as logger
from laborchestrator.engine import ScheduleManager
from laborchestrator.engine.worker_interface import (
    WorkerInterface,
    Observable,
    DummyHandler,
)
from laborchestrator.structures import SMProcess, MoveStep, SchedulingInstance, ProcessStep
from sila2.client import SilaClient

from .device_wrappers import (
    DeviceInterface,
    HumanWrapper,
    EchoWrapper,
    LabwareTransferHandler,
    WasherDispenserWrapper,
    SquidWrapper,
    SealerWrapper,
    BlueWasherWrapper,
    Cytomat2CWrapper,
)
from .server_memory import ServerMemory
try:
    from lab_adaption.slack_bot import send_slack_message
except ImportError as error:
    print(f"Warning: {error}")

    def send_slack_message(message: str):
        print(f"Slack unavailable since no token is configured. Message not sent: {message}")

try:
    from genericroboticarm.sila_server import Client as ArmClient
except ModuleNotFoundError:
    ArmClient = SilaClient
    logging.warning("Generic robotic arm seems to be not installed")


# Out comment those you want to simulate the steps instead of calling an actual sila server
USE_REAL_SERVERS = [
    "PFonRail",
    "Echo",
    "Human",
    "BCReader",
    "Washer",
    "Cytomat1",
    "Cytomat2",
    "Fridge",
    "BlueWasher",
    "MultiFlow",
    "Sealer",
    "Squid1",
    "Squid2",
    "Squid3",
    "Squid4",
]
# devices whose sila server reports with InitializationController.IsConnected whether it reaches the instrument
INSTRUMENT_CONNECTION_CHECKED = {"Washer", "MultiFlow"}
SQUIDS = {"Squid1", "Squid2", "Squid3", "Squid4"}
interactive = {"Echo", "Washer", "Sealer", "Cytomat1", "Cytomat2", "Fridge", "BlueWasher", "MultiFlow", "Squid1", "Squid2", "Squid3", "Squid4"}

# maps the device names (from the platform_config and process description) to the correct wrappers
device_wrappers: dict[str, type[DeviceInterface]] = dict(
    #PFonRail=GenericRobotArmWrapper,
    PFonRail=LabwareTransferHandler,
    Human=HumanWrapper,
    Echo=EchoWrapper,
    Echo_sim=EchoWrapper,
    Washer=WasherDispenserWrapper,
    MultiFlow=WasherDispenserWrapper,
    BlueWasher=BlueWasherWrapper,
    Sealer=SealerWrapper,
    Cytomat1=Cytomat2CWrapper,
    Cytomat2=Cytomat2CWrapper,
    Squid1=SquidWrapper,
    Squid2=SquidWrapper,
    Squid3=SquidWrapper,
    Squid4=SquidWrapper,
)

# maps the device names (from the platform_config and process description) to the correct sila server names
# those without a sila server can be left out
sila_server_name: dict[str, str] = dict(
    PFonRail="PFonRail",
    Echo="Echo",
    Human="Human",
    BCReader="BCReader",
    Echo_sim="EchoSim",
    Cytomat1="Cytomat1",
    Cytomat2="Cytomat2",
    Fridge="Fridge",
    Washer="Washer",
    BlueWasher="BlueWasher",
    MultiFlow="MultiFlow",
    Sealer="Sealer",
    Squid1="Squid1",
    Squid2="Squid2",
    Squid3="Squid3",
    Squid4="Squid4",
)
LID_STORAGE ="Hotel2"
# tells the arm to grip the plate higher, plates going into a squid need that
SQUID_OFFSET_ACTION = "offset=squid_offset"
# Pause the affected process when a step fails. An error usually leaves the platform in an unknown
# state (e.g. a plate still in the arms gripper), so dispatching the next step risks dropping it.
STOP_ON_ERROR = True
# additional waiting costs (before, after) for a plate waiting in the device.
# before: the plate was moved into the device and waits for the device's step to start
# after: the device's step finished and the plate waits to be moved out
# Waiting in the arm or in a single-slot device blocks it for other plates, waiting in storage is harmless.
# Devices that are not listed get no additional costs.
WAIT_COST_BY_DEVICE: dict[str, tuple[float, float]] = dict(
    Echo=(10, 30),
    Washer=(30, 30),
    BlueWasher=(30, 30),
    MultiFlow=(30, 30),
    Sealer=(50, 0),
    Cytomat1=(20, 20),
    Cytomat2=(20, 20),
)
# how to ask the sila server of a device for its available protocols (checked in the prerequisites)
_squid_protocols = lambda client: client.ProtocolController.AvailProtocols.get()
_washer_protocols = lambda client: client.ProtocolExecutionService.AvailableProtocols.get()
AVAILABLE_PROTOCOLS: dict[str, Callable[[SilaClient], list[str]]] = dict(
    BlueWasher=lambda client: client.BlueProtocolExecutionService.AvailableProtocols.get(),
    Washer=_washer_protocols,
    MultiFlow=_washer_protocols,
    Squid1=_squid_protocols,
    Squid2=_squid_protocols,
    Squid3=_squid_protocols,
    Squid4=_squid_protocols,
)

class Worker(WorkerInterface):
    # save the clients for repeated use
    clients: dict[str, SilaClient]

    def __init__(
        self,
        jssp: SchedulingInstance,
        schedule_manager: ScheduleManager,
        db_client: StatusDBInterface,
    ):
        super().__init__(jssp, schedule_manager, db_client)
        self.clients = {}
        self.server_memory = ServerMemory()

    def update_information_from_db(self, step: ProcessStep):
        # try to update the runtime container info from the database
        for cont_name in reversed(step.cont_names):
            try:
                cont = self.jssp.container_info_by_name[cont_name]
                # first try to find the info by barcode
                cont_info = self.db_client.get_cont_info_by_barcode(cont.barcode)
                if not cont_info:
                    # if the barcode failed, try to find the information by location
                    cont_info = self.db_client.get_container_at_position(cont.current_device, cont.current_pos)
                    if not cont_info:
                        # the container is unknown to the database, keep the runtime information
                        logger.info(f"Container {cont_name} was found neither by barcode nor by its position "
                                    f"({cont.current_device}[{cont.current_pos}]), keeping runtime information")
                        cont_info = cont
                    else:
                        logger.info("found container by its position")
                        if cont_info.barcode not in [None, "None"]:
                            logger.info(f"Taking barcode {cont_info.barcode} from database replacing {cont.barcode}")
                # copy information to the runtime environment. The database is considered more reliable
                cont.barcode = cont_info.barcode
                cont.current_pos = cont_info.current_pos
                cont.current_device = cont_info.current_device
                cont.lidded = cont_info.lidded
                cont.lid_site = cont_info.lid_site
                cont.filled = cont_info.filled
                # an empty plate type means the database does not know it, then the process' plate type stays
                if cont_info.labware_type:
                    cont.labware_type = cont_info.labware_type
            except Exception as ex:
                logger.error(f"Failed to retrieve container information from db: {ex}")

    def execute_process_step(
        self, step_id: str, device: str, device_kwargs: Dict[str, Any]
    ) -> Observable:
        logger.info(f"Execute {step_id} on device {device}")
        # get all information about the process step
        step = self.jssp.step_by_id[step_id]
        labware = [
            self.jssp.container_info_by_name[cont_name]
            for cont_name in step.cont_names
        ]
        self.update_information_from_db(step)
        if device in USE_REAL_SERVERS:
            client = self.get_client(device_name=device)
            if client:
                wrapper = device_wrappers[device]
                if isinstance(step, MoveStep):
                    if not labware:
                        raise ValueError(f"Move step {step.name} does not reference any containers")
                    cont = labware[0]
                    # provide the sila clients if current and/or target device implement interactive transfer
                    if cont.current_device in interactive:
                        device_kwargs["interactive_source"] =\
                            self.get_client(cont.current_device).LabwareTransferSiteController
                    if step.target_device.name in interactive:
                        device_kwargs["interactive_target"] =\
                            self.get_client(step.target_device.name).LabwareTransferSiteController
                    # just add it, so the following lines can add actions without KeyError
                    if "intermediate_actions" not in device_kwargs:
                        device_kwargs["intermediate_actions"] = []
                    # assure_barcode reads the barcode as well, but only compares it (see process_step_finished)
                    if step.data.get("read_barcode", False) or step.data.get("assure_barcode", False):
                        logger.info("The arm is supposed to read the barcode now.")
                        device_kwargs["intermediate_actions"].append("read_barcode")
                    # check whether its specified whether the lid must be on in the target position
                    desired_lidding_state = step.data.get("lidded", None)
                    if step.target_device.name.startswith("Squid"):
                        if cont.lidded or desired_lidding_state:
                            raise ValueError(f"{cont.name} must not be lidded when moved into {step.target_device.name}")
                        device_kwargs["intermediate_actions"].append(SQUID_OFFSET_ACTION)
                    if desired_lidding_state is not None:
                        # check whether the desired state is already there
                        if not desired_lidding_state == cont.lidded:
                            if not desired_lidding_state:
                                next_free_slot = next(
                                    (slot for slot in self.db_client.get_all_positions(LID_STORAGE)
                                    if self.db_client.position_empty(LID_STORAGE, slot)),
                                    None)
                                if next_free_slot is None:
                                    logging.error("There is no free slot in the lid storage")
                                lidding_cmd = f"unlid_{LID_STORAGE}_{next_free_slot}"
                                # store the information for later
                                step.data["lid_target"] = [LID_STORAGE, next_free_slot]
                            else:
                                # put on the lid
                                lid_position = cont.lid_site
                                if lid_position is None:
                                    logging.error(f"position of lid of {cont} is undefined")
                                lidding_cmd = f"lid_{lid_position[0]}_{lid_position[1]}"
                            device_kwargs["intermediate_actions"].append(lidding_cmd)
                # starts the command on the device and returns an Observable
                observable = wrapper.get_SiLA_handler(
                    step, labware, client, **device_kwargs
                )
                return observable
        # for all simulated devices, this simply wraps a sleep command into an Observable
        handler = DummyHandler(randint(2, 12))
        # the protocol will take between 2 and 12 seconds
        handler.run_protocol(None)
        return handler

    def get_client(self, device_name, timeout: float = 5) -> SilaClient | None:
        server_name = sila_server_name.get(device_name, None)
        if server_name:
            client = self.clients.get(device_name, None)
            if client:
                # check if the server still responds
                try:
                    name = client.SiLAService.ServerName.get()
                    assert name == server_name
                    return client
                except AssertionError:
                    logging.error(f"The server on {client.address}:{client.port} has changed its name")
                    self.clients.pop(device_name)
                except ConnectionError:
                    # the server seems to be offline
                    self.clients.pop(device_name)
            client = self.server_memory.load_from_memory(server_name)
            if client:
                self.clients[device_name] = client
                return client
            # try to discover the matching server by its server name
            try:
                client = SilaClient.discover(
                    server_name=server_name, timeout=timeout, insecure=True,
                )
                self.clients[device_name] = client
                self.server_memory.memorize(client)
                return client
            except TimeoutError:
                logging.error(f"Could not connect to {server_name}: TimeoutError")
        return None

    def process_step_finished(self, step_id: str, result: Optional[NamedTuple]):
        # get all information about the process step
        step = self.jssp.step_by_id[step_id]
        labware = self.jssp.container_info_by_name[step.cont]
        # the barcode the labware is supposed to have, assure_barcode compares the read one against it
        expected_barcode = labware.barcode
        if step.data.get("read_barcode", False):
            print("We did read a barcode during the move")
            bc_reader_client = self.get_client("BCReader")
            if bc_reader_client:
                try:
                    last_read_barcode = bc_reader_client.BarcodeReaderService.LastBarcode.get()
                    reading_time = bc_reader_client.BarcodeReaderService.LastReadingTime.get()
                    reading_time = reading_time.replace(tzinfo=None)
                except Exception as e:
                    logging.error(f"Error occurred while fetching barcode information: {e}")
                    last_read_barcode = None
                # check if some barcode was read since the step started
                if not last_read_barcode or reading_time < step.start:
                    barcode = f"Grumpycat_{randint(0, 99999)}"
                    logging.warning(
                        f"{datetime.now()}: Seems like barcode reading failed. Generated random barcode {barcode}")
                else:
                    barcode = bc_reader_client.BarcodeReaderService.LastBarcode.get()
                    print(f"barcode is {barcode}")
                labware.barcode = barcode
                self.db_client.set_barcode(labware)
        if step.data.get("lidded", False):
            self.db_client.lidded_container(labware, None, None)
        if step.data.get("lid_target", None):
            self.db_client.unlidded_container(labware, *step.data["lid_target"])
        super().process_step_finished(step_id, result)
        # checked after the position is saved, so the database still knows where the labware is
        if step.data.get("assure_barcode", False):
            problem = self._check_assured_barcode(step, expected_barcode)
            if problem:
                # the observer keeps the step in error state instead of finishing it
                self.set_step_error(step, problem)

    def _check_assured_barcode(self, step: ProcessStep, expected_barcode: str | None) -> str | None:
        """
        Compares the barcode read during the step with the expected one. Unlike read_barcode, it changes neither the
        labware nor the database.
        :return: None if they match (or the step was simulated), the problem otherwise
        """
        device = step.main_device.name
        if device not in USE_REAL_SERVERS or "BCReader" not in USE_REAL_SERVERS:
            logger.info(f"Not checking the barcode in {step.name}, since {device} or the barcode reader is simulated")
            return None
        bc_reader_client = self.get_client("BCReader")
        if not bc_reader_client:
            return f"Could not assure the barcode {expected_barcode} in {step.name}: the barcode reader is unreachable."
        try:
            read_barcode = bc_reader_client.BarcodeReaderService.LastBarcode.get()
            reading_time = bc_reader_client.BarcodeReaderService.LastReadingTime.get().replace(tzinfo=None)
        except Exception as ex:
            return f"Could not assure the barcode {expected_barcode} in {step.name}: {ex}"
        # check if some barcode was read since the step started
        if not read_barcode or reading_time < step.start:
            return f"Could not assure the barcode {expected_barcode} in {step.name}: no barcode was read."
        if read_barcode != expected_barcode:
            return f"Wrong labware in {step.name}: expected the barcode {expected_barcode}, but read {read_barcode}."
        logger.info(f"Assured the barcode {read_barcode} in {step.name}")
        return None

    def check_prerequisites(self, process: SMProcess) -> Tuple[bool, str]:
        """
        :return: whether the process is ready to start (False as soon as any check found a problem or the check
            itself failed) and a report of the problems found
        """
        message = ""
        ready = False
        try:
            # collect all devices we need to control in this process
            needed_clients = self._collect_required_clients(process)
            print("needed clients: ", needed_clients)
            # try to create and connect all required clients
            message += self._try_client_creation(needed_clients)
            # connect the arm to all interacting devices
            message += self._check_implicit_interaction_connections(needed_clients)
            # check whether the BlueWasher is initialized (if its needed)
            if "BlueWasher" in self.clients:
                message += self._check_bluewsher_status()
            # check whether the Washer and MultiFlow sila servers reach their instruments (if they are needed)
            for device_name in sorted(INSTRUMENT_CONNECTION_CHECKED & needed_clients):
                message += self._check_instrument_connection(device_name)
            # check whether the Echo sila server reaches its micro service (if the Echo is needed)
            if "Echo" in needed_clients:
                message += self._check_echo_connection()
            # check whether the Fridge reports ready (if the Fridge is needed)
            if "Fridge" in needed_clients:
                message += self._check_fridge_ready()
            # check whether someone else has locked one of the needed microscopes
            for device_name in sorted(SQUIDS & needed_clients):
                message += self._check_squid_lock(device_name)
            # check whether all protocols that will be used in the process actually exist on the servers
            message += self._check_protocol_existence(process)
            # check whether the database contradicts itself
            message += self._check_database_health()
            # check whether every labware the process needs is registered where the process expects it
            message += self._check_labware_presence(process)

            # every check reports its problems as text, so no text means no problems
            ready = not message
            if message:
                message = f"Problems with starting {process.name}:\n {message}"
            else:
                message = "No Problems detected :-)\n"
        except Exception:
            ready = False
            logging.warning(f"proces prerequisite check for {process.name} failed\n{traceback.format_exc()}")
            message += f"proces prerequisite check for {process.name} failed\n{traceback.format_exc()}"
        return ready, message

    def determine_destination_position(self, step: MoveStep) -> Optional[int]:
        if step.target_device.name == "Echo":
            labware_role = step.data.get("role", "")
            print(f"labware role is {labware_role}")
            if not labware_role:
                logging.warning(f"Role of plate going into Echo not specified in step {step.name}."
                                f" Assuming next free position")
            if labware_role == "source":
                return 0
            elif labware_role == "destination":
                return 1
        # checks the database for the free position with the lowest index
        return super().determine_destination_position(step)

    def adjust_waiting_costs(self, process: SMProcess) -> None:
        step_by_name = {step.name: step for step in process.steps}
        for step in process.steps:
            for prior_name in step.prior:
                prior = step_by_name.get(prior_name, None)
                # priors might also be variables or computations
                if prior is None:
                    continue
                waiting_location = self._waiting_location(prior)
                cost_before, cost_after = WAIT_COST_BY_DEVICE.get(waiting_location, (0, 0))
                # after a movement the plate waits for its treatment, otherwise the treatment is done
                extra_cost = cost_before if isinstance(prior, MoveStep) else cost_after
                if extra_cost:
                    step.wait_cost[prior_name] = step.wait_cost.get(prior_name, 0) + extra_cost

    @staticmethod
    def _waiting_location(step: ProcessStep) -> str | None:
        """
        The device where the plate waits after the given step finished. After a movement this is the target,
        otherwise it's the device that executed the step.
        """
        used_device = step.target_device if isinstance(step, MoveStep) else step.main_device
        if used_device is None:
            return None
        return used_device.preferred or used_device.name

    def report_error(self, error_message: str, step_id: str | None = None, process_name: str | None = None):
        report = f"reporting error {error_message} from step {step_id} from process {process_name}"
        if STOP_ON_ERROR and process_name:
            self.jssp.stop_process(process_name)
            report += f"\nPaused {process_name}. Recover the platform and resume manually."
        send_slack_message(report)
    
    def _collect_required_clients(self, process: SMProcess) -> set[str]:
        needed_clients = set()
        for step in process.steps:
            # collect all devices that will be needed (including source and target)
            for needed in step.used_devices:
                preference = needed.preferred
                if preference and preference in USE_REAL_SERVERS:
                    needed_clients.add(preference)
            # check if the barcode reader is needed
            if isinstance(step, MoveStep):
                if step.data.get("read_barcode", False) or step.data.get("assure_barcode", False):
                    needed_clients.add("BCReader")
        # these might not be explicitly marked as source in the first movement
        for cont in process.containers:
            needed_clients.add(cont.current_device)
        return needed_clients
    
    def _try_client_creation(self, device_names: set[str]) -> str:
        message = ""
        for device_name in device_names:
            if device_name in USE_REAL_SERVERS:
                if not self.get_client(device_name, timeout=5):
                    message += f"Client creation for {device_name} failed.\n"
                else:
                    print(f"created client for {device_name}")
        return message

    def _check_implicit_interaction_connections(self, device_names: set[str]) -> str:
        message = ""
        if "PFonRail" in self.clients:
            arm_client = self.get_client("PFonRail")
            set_for_interaction = arm_client.ImplicitInteractionService.CurrentDeviceSet.get()
            # check if all interacting devices are set for implicit interaction
            interacting = device_names & interactive
            for device in interacting:
                if device not in set_for_interaction:
                    message += f"{device} should be set for implicit interaction.\n"
                else:
                    success = arm_client.ImplicitInteractionService.ConnectToDevice(
                        sila_server_name[device], Timeout=5).Success
                    if not success:
                        message += f"Failed to connect arm to {device}.\n"
        return message

    def _check_bluewsher_status(self) -> str:
        bluewasher_client = self.get_client("BlueWasher")
        controller = bluewasher_client.BlueInitializationController
        try:
            if not controller.IsConnected.get():
                return "BlueWasher is not connected.\n"
            if not controller.Initialized.get():
                return "BlueWasher is connected but not initialized.\n"
        except Exception as ex:
            logging.exception("Failed to check BlueWasher status")
            return f"BlueWasher prerequisite check failed: {ex}\n"
        return ""

    def _check_instrument_connection(self, device_name: str) -> str:
        """
        The Washer and MultiFlow sila servers keep running when their instrument is switched off or
        unplugged. IsConnected asks the instrument for its serial number, so it tells whether it answers.
        """
        client = self.get_client(device_name)
        if not client:
            # already reported by the client creation check
            return ""
        try:
            if not client.InitializationController.IsConnected.get():
                return f"{device_name} is not connected.\n"
        except Exception as ex:
            logging.exception(f"Failed to check the {device_name} connection")
            return f"{device_name} prerequisite check failed: {ex}\n"
        return ""

    def _check_echo_connection(self) -> str:
        """
        The Echo sila server only talks to the instrument via a micro service (the C# cs_service) which
        might be down or disconnected even though the sila server itself answers.
        """
        echo_client = self.get_client("Echo")
        try:
            if not echo_client.ConnectionController.ConnectionAlive.get():
                return "The Echo sila server is not connected to its micro service.\n"
        except Exception as ex:
            logging.exception("Failed to check the Echo connection to its micro service")
            return f"Echo prerequisite check failed: {ex}\n"
        return ""

    def _check_fridge_ready(self) -> str:
        """
        The Fridge (Liconic) still executes commands when its ready flag is not set, but then every
        load and unload runs into a timeout.
        """
        fridge_client = self.get_client("Fridge")
        if not fridge_client:
            # already reported by the client creation check
            return ""
        try:
            if not fridge_client.DeviceManagementService.Status.get().SystemReady:
                return "The Fridge is not ready (SystemReady flag is not set).\n"
        except Exception as ex:
            logging.exception("Failed to check the Fridge status")
            return f"Fridge prerequisite check failed: {ex}\n"
        return ""

    def _check_squid_lock(self, device_name: str) -> str:
        """
        The microscope refuses all movements while another client (e.g. its web interface) holds its lock.
        """
        client = self.get_client(device_name)
        if not client:
            # already reported by the client creation check
            return ""
        try:
            if client.StageController.LockOwner.get() == "other":
                return f"{device_name} is locked by another client (e.g. its web interface).\n"
        except Exception as ex:
            logging.exception(f"Failed to check the lock of {device_name}")
            return f"{device_name} lock check failed: {ex}\n"
        return ""

    def _check_database_health(self) -> str:
        try:
            if not self.db_client.health_check():
                return ("The database is inconsistent. Check the log for duplicate barcodes or slots that are"
                        " registered as holding more than one labware.\n")
        except Exception as ex:
            logging.exception("Database health check failed")
            return f"Database health check failed: {ex}\n"
        return ""

    def _check_labware_presence(self, process: SMProcess) -> str:
        """
        Every labware of the process must be in the database at the position the process expects it.
        Labware defined by barcode is looked up by barcode, the rest by its position.
        """
        message = ""
        for cont in process.containers:
            cont_in_db = self.db_client.get_cont_info_by_barcode(cont.barcode) if cont.barcode else None
            if cont_in_db is None:
                cont_in_db = self.db_client.get_container_at_position(cont.current_device, cont.current_pos)
                if cont_in_db is None:
                    message += (f"Labware {cont.name} (barcode {cont.barcode}) is not registered in the database"
                                f" at {cont.current_device}[{cont.current_pos}].\n")
                    continue
            if (cont_in_db.current_device, cont_in_db.current_pos) != (cont.current_device, cont.current_pos):
                message += (f"Labware {cont.name} is expected at {cont.current_device}[{cont.current_pos}] but the"
                            f" database has it at {cont_in_db.current_device}[{cont_in_db.current_pos}].\n")
        return message

    def _check_protocol_existence(self, process: SMProcess) -> str:
        message = ""
        for step in process.steps:
            protocol_name = step.data.get("protocol", None)
            device_name = step.used_devices[0].preferred
            get_protocols = AVAILABLE_PROTOCOLS.get(device_name, None)
            if not protocol_name or device_name not in USE_REAL_SERVERS or not get_protocols:
                continue
            client = self.get_client(device_name)
            if client is None:
                continue
            normalized_protocol = self._normalize_protocol_identifier(protocol_name, device_name)
            available_protocols = {
                self._normalize_protocol_identifier(protocol, device_name)
                for protocol in get_protocols(client)
            }
            if normalized_protocol not in available_protocols:
                message += f"Protocol {protocol_name} for device {device_name} not found.\n"
        return message

    @staticmethod
    def _normalize_protocol_identifier(protocol_name: str, device_name: str) -> str:
        normalized_name = protocol_name.replace("\\", "/")

        if device_name == "BlueWasher":
            possible_index, separator, possible_name = normalized_name.partition(" ")
            if separator and possible_index.isdigit():
                normalized_name = possible_name
            # the BlueWasher firmware stores every program as "_<name>.prog", so "_washopt_0" is "washopt_0"
            return Path(normalized_name).stem.removeprefix("_")

        return Path(normalized_name).stem
