import QtQuick
import QtQuick.Effects
import ".."

Item {
    id: glowRoot
    objectName: effectData !== null ? "glowEffect" : ""
    visible: effectData !== null

    property var effectData: null
    property real glowRadius: (effectData && effectData.radius !== undefined) ? Number(effectData.radius) : 12
    property string drawingKind: "highlight" // "highlight" or "marker"
    property color drawingColor: drawingKind === "marker" ? Theme.colorDrawingPointer : Theme.colorDrawingHighlight
    property color glowColor: (effectData && effectData.colour !== undefined && effectData.colour !== "") ? effectData.colour : drawingColor

    property real boxX: 0
    property real boxY: 0
    property real boxW: 0
    property real boxH: 0
    property real boxRadius: Theme.radiusMd

    property real markerX: 0
    property real markerY: 0

    readonly property real markerGlowSize: 26.0 + glowRadius * 4.0

    x: drawingKind === "highlight" ? (boxX - 2.5 - glowRadius * 2.0) : (markerX - markerGlowSize / 2.0)
    y: drawingKind === "highlight" ? (boxY - 2.5 - glowRadius * 2.0) : (markerY - markerGlowSize / 2.0)
    width: drawingKind === "highlight" ? (boxW + 5.0 + glowRadius * 4.0) : markerGlowSize
    height: drawingKind === "highlight" ? (boxH + 5.0 + glowRadius * 4.0) : markerGlowSize

    Item {
        id: outlineSource
        anchors.fill: parent
        visible: false

        // Highlight outline copy
        Rectangle {
            objectName: "highlightOutlineCopy"
            visible: glowRoot.drawingKind === "highlight"
            anchors.centerIn: parent
            width: glowRoot.boxW + 5.0
            height: glowRoot.boxH + 5.0
            radius: glowRoot.boxRadius + 1.25
            color: "transparent"
            border.width: 5.0
            border.color: glowRoot.glowColor
            antialiasing: true
        }

        // Marker ring copy
        Rectangle {
            id: markerRingCopy
            objectName: "markerRingCopy"
            visible: glowRoot.drawingKind === "marker"
            anchors.centerIn: parent
            width: 26
            height: 26
            radius: 13
            color: "transparent"
            border.width: 4
            border.color: glowRoot.glowColor
            antialiasing: true
        }
    }

    Loader {
        id: multiEffectLoader
        anchors.fill: parent
        active: glowRoot.visible && glowRoot.effectData !== null
        sourceComponent: MultiEffect {
            id: multiEffect
            objectName: "multiEffect"
            anchors.fill: parent
            source: outlineSource
            blurEnabled: true
            blurMax: glowRoot.glowRadius
            blur: 1.0
        }
    }
}
