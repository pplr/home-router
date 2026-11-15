SUMMARY = "Router SSD SMART wear as node_exporter textfile metrics"
DESCRIPTION = " \
    An hourly timer reads the boot SSD's SMART attributes with smartctl \
    and writes /run/node-exporter/textfile/ssd-wear.prom: health, power-on \
    hours, every raw attribute and, for the Innodisk mSATA 3ME, the decoded \
    average/maximum block erase counts — for the Grafana 'Router Overview' \
    dashboard and superfan's wear alerts. \
"
LICENSE = "MIT"
LIC_FILES_CHKSUM = "file://${COREBASE}/meta/COPYING.MIT;md5=3da9cfbcb788c80a0384361b4de20420"

SRC_URI = " \
    file://ssd-wear-metrics.sh \
    file://ssd-wear-metrics.service \
    file://ssd-wear-metrics.timer \
"

S = "${UNPACKDIR}"

inherit systemd allarch

# The service has no [Install]: only the timer starts it.
SYSTEMD_SERVICE:${PN} = "ssd-wear-metrics.timer"
SYSTEMD_AUTO_ENABLE:${PN} = "enable"

# The output directory is created by node-exporter's tmpfiles.d entry.
# smartmontools ships smartd too, but its unit stays disabled (recipe
# default) — this timer is the only consumer.
RDEPENDS:${PN} = "jq node-exporter smartmontools"

do_install() {
    install -d ${D}${libexecdir}
    install -m 0755 ${UNPACKDIR}/ssd-wear-metrics.sh ${D}${libexecdir}/ssd-wear-metrics.sh

    install -d ${D}${systemd_system_unitdir}
    install -m 0644 ${UNPACKDIR}/ssd-wear-metrics.service ${UNPACKDIR}/ssd-wear-metrics.timer \
        ${D}${systemd_system_unitdir}/
}

FILES:${PN} = " \
    ${libexecdir}/ssd-wear-metrics.sh \
    ${systemd_system_unitdir}/ssd-wear-metrics.service \
    ${systemd_system_unitdir}/ssd-wear-metrics.timer \
"
