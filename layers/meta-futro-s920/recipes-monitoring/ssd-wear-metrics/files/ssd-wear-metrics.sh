#!/bin/sh
# Render the router SSD's SMART data as node_exporter textfile metrics:
#
#   router_ssd_info{device,model,serial,firmware} 1
#   router_ssd_smart_passed{device}               1 | 0
#   router_ssd_power_on_hours{device}
#   router_ssd_smart_attribute_raw{device,id,name}   every attribute's raw value
#   router_ssd_erase_count{device,stat="average|max"}   Innodisk 3ME only
#   router_ssd_rated_erase_cycles{device}               Innodisk 3ME only
#
# The 8 GB Innodisk mSATA 3ME's model string ("Innodisk DEMSR- 08GB mSATA
# 3ME A") doesn't match smartmontools' "Innodisk 1ME3/3ME/3SE" drivedb
# entry, so smartctl names most attributes Unknown_*. The meanings below
# are that entry's: 173 Erase_Count is raw16, but the entry doesn't say
# which word is which. Read on this drive (raw 0x038B02F0): low word 752,
# middle word 907 — max >= avg makes the low word the average and the
# middle word the maximum. 235 Later_Bad_Block (grown bad blocks) and 176
# Uncorr_RECORD_Count are exported as raw attributes; rules key on the id.
# The 3,000 rated P/E cycles are the 3ME family's MLC datasheet figure.
#
# Wear moves slowly, so an hourly timer is plenty; SMART reads are cheap
# and don't wake anything up on an always-on SSD.
set -eu

DEV="${DEV:-/dev/sda}"
SMARTCTL="${SMARTCTL:-smartctl}"
OUT_DIR="${OUT_DIR:-/run/node-exporter/textfile}"
OUT="$OUT_DIR/ssd-wear.prom"
# node_exporter only reads *.prom, so the temporary name must not end in it.
TMP="$OUT.tmp"

# smartctl's exit status is a bit mask; only bits 0-1 (bad command line,
# device open failed) mean there is no data to render.
rc=0
json=$("$SMARTCTL" --json -i -H -A "$DEV") || rc=$?
if [ $((rc & 3)) -ne 0 ]; then
    echo "smartctl failed on $DEV (exit $rc)" >&2
    exit 1
fi

# shellcheck disable=SC2016  # $dev is a jq variable
JQ_PROGRAM='
def esc: tostring | gsub("\\\\"; "\\\\") | gsub("\""; "\\\"") | gsub("\n"; "\\n");
def word($n): (. / pow(65536; $n) | floor) % 65536;
"device=\"\($dev)\"" as $d
# The 3ME reports attribute 1 twice (the second slot, after 192, holds
# 0x20000000000); two series with identical labels would make node_exporter
# reject the file, so keep the first occurrence of each id.
| (.ata_smart_attributes.table // [] | unique_by(.id)) as $attrs
| "# HELP router_ssd_info SSD identity.",
  "# TYPE router_ssd_info gauge",
  "router_ssd_info{\($d),model=\"\(.model_name | esc)\",serial=\"\(.serial_number | esc)\",firmware=\"\(.firmware_version | esc)\"} 1",
  "# HELP router_ssd_smart_passed SMART overall-health self-assessment (1 = PASSED).",
  "# TYPE router_ssd_smart_passed gauge",
  "router_ssd_smart_passed{\($d)} \(if .smart_status.passed then 1 else 0 end)",
  "# HELP router_ssd_power_on_hours SMART power-on hours.",
  "# TYPE router_ssd_power_on_hours counter",
  "router_ssd_power_on_hours{\($d)} \(.power_on_time.hours // 0)",
  "# HELP router_ssd_smart_attribute_raw Raw value of each SMART attribute.",
  "# TYPE router_ssd_smart_attribute_raw gauge",
  ($attrs[] | "router_ssd_smart_attribute_raw{\($d),id=\"\(.id)\",name=\"\(.name | esc)\"} \(.raw.value)"),
  ( select(.model_name | test("^Innodisk .*3ME"))
    | ($attrs[] | select(.id == 173) | .raw.value) as $erase
    | "# HELP router_ssd_erase_count Flash block erase count (Innodisk attribute 173).",
      "# TYPE router_ssd_erase_count gauge",
      "router_ssd_erase_count{\($d),stat=\"average\"} \($erase | word(0))",
      "router_ssd_erase_count{\($d),stat=\"max\"} \($erase | word(1))",
      "# HELP router_ssd_rated_erase_cycles Rated P/E cycles of the flash (Innodisk 3ME MLC datasheet).",
      "# TYPE router_ssd_rated_erase_cycles gauge",
      "router_ssd_rated_erase_cycles{\($d)} 3000" )
'

printf '%s\n' "$json" | jq -r --arg dev "${DEV##*/}" "$JQ_PROGRAM" > "$TMP"
mv -f "$TMP" "$OUT"
