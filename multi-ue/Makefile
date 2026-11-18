# Run the complete dual-UE ZMQ radio stack on ran.
.DEFAULT_GOAL := cp

ROOT := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
CONFIG_DIR ?= $(ROOT)
RUN_DIR ?= $(abspath $(ROOT)../.local/multi-ue)
OCUDU_BUILD ?= $(abspath $(ROOT)../../ocudu/build)
SRSRAN_BUILD ?= $(abspath $(ROOT)../../thesis-srsRAN_4G/build)
SUDO ?= sudo
UE_ROUTE_TIMEOUT ?= 90
PING_DEST ?= 8.8.8.8

.PHONY: cp up du ue ue2 gnu ue-ping

cp:
	@mkdir -p "$(RUN_DIR)/logs" "$(RUN_DIR)/pcaps"
	cd "$(RUN_DIR)" && $(SUDO) "$(OCUDU_BUILD)/apps/cu_cp/ocucp" -c "$(CONFIG_DIR)/cu_cp.yml"

up:
	@mkdir -p "$(RUN_DIR)/logs" "$(RUN_DIR)/pcaps"
	cd "$(RUN_DIR)" && $(SUDO) "$(OCUDU_BUILD)/apps/cu_up/ocuup" -c "$(CONFIG_DIR)/cu_up.yml"

du:
	@mkdir -p "$(RUN_DIR)/logs" "$(RUN_DIR)/pcaps"
	cd "$(RUN_DIR)" && $(SUDO) "$(OCUDU_BUILD)/apps/du/odu" -c "$(CONFIG_DIR)/du_zmq.yml"

ue:
	@mkdir -p "$(RUN_DIR)/logs" "$(RUN_DIR)/pcaps"
	cd "$(RUN_DIR)" && $(SUDO) bash "$(ROOT)run-ue.sh" "$(SRSRAN_BUILD)/srsue/src/srsue" "$(CONFIG_DIR)/ue.conf" "$(UE_ROUTE_TIMEOUT)"

ue2:
	@mkdir -p "$(RUN_DIR)/logs" "$(RUN_DIR)/pcaps"
	cd "$(RUN_DIR)" && $(SUDO) bash "$(ROOT)run-ue.sh" "$(SRSRAN_BUILD)/srsue/src/srsue" "$(CONFIG_DIR)/ue2.conf" "$(UE_ROUTE_TIMEOUT)"

gnu:
	@mkdir -p "$(RUN_DIR)/gnuradio"
	grcc -o "$(RUN_DIR)/gnuradio" -r "$(CONFIG_DIR)/multi_ue_scenario.grc"

ue-ping:
	$(SUDO) bash "$(ROOT)check-ue-network.sh" "$(PING_DEST)"
