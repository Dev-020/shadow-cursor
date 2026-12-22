import QtQuick
import "."
import "effects"

Item {
    id: markerRoot

    property var geometry: (typeof model !== "undefined" && model && model.geometry) ? model.geometry : ({x: 0, y: 0})
    property var props: (typeof model !== "undefined" && model && model.props) ? model.props : ({})
    property string fontFamily: (typeof root !== "undefined" && root && root.fontFamily) ? root.fontFamily : Theme.fontFamilyUi
    property var effects: (typeof model !== "undefined" && model && model.effects) ? model.effects : []
    property string drawingState: (typeof model !== "undefined" && model && model.drawingState) ? model.drawingState : "shown"
    property bool animate: (typeof model !== "undefined" && model && model.animate !== undefined) ? Boolean(model.animate) : false

    function findEffect(kind) {
        if (!effects) return null;
        for (var i = 0; i < effects.length; ++i) {
            if (effects[i].type === kind) return effects[i];
        }
        return null;
    }

    readonly property real markerX: geometry && geometry.x !== undefined ? Number(geometry.x) : 0
    readonly property real markerY: geometry && geometry.y !== undefined ? Number(geometry.y) : 0
    readonly property string labelText: props && props.label ? String(props.label) : ""
    readonly property color baseColor: (props && props.color) ? props.color : Theme.colorDrawingPointer

    readonly property var fadeData: findEffect("fade")
    readonly property var pulseData: findEffect("pulse")
    readonly property var glowData: findEffect("glow")
    readonly property var drawOnData: findEffect("draw_on")
    readonly property var colourToData: findEffect("colour_to")

    width: markerX * 2
    height: markerY * 2
    transformOrigin: Item.Center

    readonly property color markerColor: (colourToData && colourToLoader.item) ? colourToLoader.item.currentColor : baseColor

    Fade {
        id: fadeEffect
        effectData: markerRoot.fadeData
        drawingState: markerRoot.drawingState
    }

    Loader {
        id: pulseLoader
        active: markerRoot.pulseData !== null
        sourceComponent: Pulse {
            target: markerRoot
            effectData: markerRoot.pulseData
            animate: markerRoot.animate
            drawingState: markerRoot.drawingState
        }
    }

    Loader {
        id: colourToLoader
        active: markerRoot.colourToData !== null
        sourceComponent: ColourTo {
            effectData: markerRoot.colourToData
            fromColor: markerRoot.baseColor
        }
    }

    // Glow under the sharp item
    Glow {
        id: glowEffect
        effectData: markerRoot.glowData
        drawingKind: "marker"
        drawingColor: markerRoot.markerColor
        markerX: markerRoot.markerX
        markerY: markerRoot.markerY
        z: -1
    }

    // Outer ring: radius 11 (22x22, border 2 grown for pen stroke matching)
    Rectangle {
        id: outerRingFill
        x: markerRoot.markerX - 11
        y: markerRoot.markerY - 11
        width: 22
        height: 22
        radius: 11
        color: Qt.rgba(markerRoot.markerColor.r, markerRoot.markerColor.g, markerRoot.markerColor.b, Theme.opacityMarkerFill)
        border.width: markerRoot.drawOnData !== null ? 0 : 2
        border.color: markerRoot.markerColor
        antialiasing: true
    }

    // DrawOn outline when active
    Loader {
        id: drawOnLoader
        active: markerRoot.drawOnData !== null
        sourceComponent: DrawOn {
            effectData: markerRoot.drawOnData
            drawingKind: "marker"
            centerX: markerRoot.markerX
            centerY: markerRoot.markerY
            arcRadius: 10.0
            strokeWidth: 2.0
            strokeColor: markerRoot.markerColor
        }
    }

    // Inner dot: radius 4
    Rectangle {
        x: markerRoot.markerX - 4
        y: markerRoot.markerY - 4
        width: 8
        height: 8
        radius: 4
        color: markerRoot.markerColor
        antialiasing: true
    }

    // Small label chip
    Rectangle {
        visible: markerRoot.labelText.length > 0
        x: markerRoot.markerX + 14
        y: markerRoot.markerY - height / 2
        width: labelTextItem.implicitWidth + 12
        height: labelTextItem.implicitHeight + 4
        radius: Theme.radiusSm
        color: Theme.colorDrawingLabelPlate
        antialiasing: true

        Text {
            id: labelTextItem
            anchors.centerIn: parent
            text: markerRoot.labelText
            textFormat: Text.PlainText
            font.family: markerRoot.fontFamily
            font.pointSize: Theme.fontSizeMd * 72.0 / 96.0
            font.weight: Theme.fontWeightStrong
            color: Theme.colorDrawingText
        }
    }
}
