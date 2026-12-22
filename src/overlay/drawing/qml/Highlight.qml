import QtQuick
import QtQuick.Shapes
import "."
import "effects"

Item {
    id: highlightRoot

    property var geometry: (typeof model !== "undefined" && model && model.geometry) ? model.geometry : ({x: 0, y: 0, w: 0, h: 0})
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

    readonly property real boxX: geometry && geometry.x !== undefined ? Number(geometry.x) : 0
    readonly property real boxY: geometry && geometry.y !== undefined ? Number(geometry.y) : 0
    readonly property real boxW: geometry && geometry.w !== undefined ? Number(geometry.w) : 0
    readonly property real boxH: geometry && geometry.h !== undefined ? Number(geometry.h) : 0
    readonly property string labelText: props && props.label ? String(props.label) : ""
    readonly property color baseColor: (props && props.color) ? props.color : Theme.colorDrawingHighlight

    readonly property var quadData: (geometry && geometry.quad && geometry.quad.length === 4) ? geometry.quad : null
    readonly property bool isQuad: quadData !== null
    readonly property int quadRendererType: quadShape.preferredRendererType

    readonly property var fadeData: findEffect("fade")
    readonly property var pulseData: findEffect("pulse")
    readonly property var glowData: findEffect("glow")
    readonly property var drawOnData: findEffect("draw_on")
    readonly property var colourToData: findEffect("colour_to")

    readonly property real boxCenterX: boxX + boxW / 2
    readonly property real boxCenterY: boxY + boxH / 2
    width: boxCenterX * 2
    height: boxCenterY * 2
    transformOrigin: Item.Center

    readonly property color highlightColor: (colourToData && colourToLoader.item) ? colourToLoader.item.currentColor : baseColor

    Fade {
        id: fadeEffect
        effectData: highlightRoot.fadeData
        drawingState: highlightRoot.drawingState
    }

    Loader {
        id: pulseLoader
        active: !highlightRoot.isQuad && highlightRoot.pulseData !== null
        sourceComponent: Pulse {
            target: highlightRoot
            effectData: highlightRoot.pulseData
            animate: highlightRoot.animate
            drawingState: highlightRoot.drawingState
        }
    }

    Loader {
        id: colourToLoader
        active: !highlightRoot.isQuad && highlightRoot.colourToData !== null
        sourceComponent: ColourTo {
            effectData: highlightRoot.colourToData
            fromColor: highlightRoot.baseColor
        }
    }

    // Glow under the sharp item
    Glow {
        id: glowEffect
        visible: !highlightRoot.isQuad
        effectData: highlightRoot.glowData
        drawingKind: "highlight"
        drawingColor: highlightRoot.highlightColor
        boxX: highlightRoot.boxX
        boxY: highlightRoot.boxY
        boxW: highlightRoot.boxW
        boxH: highlightRoot.boxH
        boxRadius: Theme.radiusMd
        z: -1
    }

    // Highlight box (grown by 1.25 on each side for pen stroke matching)
    Rectangle {
        id: highlightBoxFill
        visible: !highlightRoot.isQuad
        x: highlightRoot.boxX - 1.25
        y: highlightRoot.boxY - 1.25
        width: highlightRoot.boxW + 2.5
        height: highlightRoot.boxH + 2.5
        radius: Theme.radiusMd + 1.25
        color: Qt.rgba(highlightRoot.highlightColor.r, highlightRoot.highlightColor.g, highlightRoot.highlightColor.b, Theme.opacityDrawingFill)
        border.width: highlightRoot.drawOnData !== null ? 0 : 2.5
        border.color: highlightRoot.highlightColor
        antialiasing: true
    }

    // Quad highlight (#081 A4b Decision 8)
    Shape {
        id: quadShape
        objectName: "quadShape"
        visible: highlightRoot.isQuad
        preferredRendererType: Shape.CurveRenderer
        asynchronous: false

        ShapePath {
            strokeColor: highlightRoot.highlightColor
            strokeWidth: 2.5
            fillColor: Qt.rgba(highlightRoot.highlightColor.r, highlightRoot.highlightColor.g, highlightRoot.highlightColor.b, Theme.opacityDrawingFill)
            joinStyle: ShapePath.MiterJoin

            startX: highlightRoot.quadData ? highlightRoot.quadData[0][0] : 0
            startY: highlightRoot.quadData ? highlightRoot.quadData[0][1] : 0

            PathPolyline {
                path: highlightRoot.quadData ? [
                    Qt.point(highlightRoot.quadData[0][0], highlightRoot.quadData[0][1]),
                    Qt.point(highlightRoot.quadData[1][0], highlightRoot.quadData[1][1]),
                    Qt.point(highlightRoot.quadData[2][0], highlightRoot.quadData[2][1]),
                    Qt.point(highlightRoot.quadData[3][0], highlightRoot.quadData[3][1]),
                    Qt.point(highlightRoot.quadData[0][0], highlightRoot.quadData[0][1])
                ] : []
            }
        }
    }

    // DrawOn outline when active
    Loader {
        id: drawOnLoader
        active: !highlightRoot.isQuad && highlightRoot.drawOnData !== null
        sourceComponent: DrawOn {
            effectData: highlightRoot.drawOnData
            drawingKind: "highlight"
            boxX: highlightRoot.boxX
            boxY: highlightRoot.boxY
            boxW: highlightRoot.boxW
            boxH: highlightRoot.boxH
            boxRadius: Theme.radiusMd
            strokeWidth: 2.5
            strokeColor: highlightRoot.highlightColor
        }
    }

    // Chip
    Rectangle {
        id: chip
        objectName: "chip"
        visible: highlightRoot.labelText.length > 0
        width: labelTextItem.implicitWidth + 14
        height: labelTextItem.implicitHeight + 6
        x: highlightRoot.isQuad ? highlightRoot.quadData[0][0] : highlightRoot.boxX
        y: {
            var anchorY = highlightRoot.isQuad ? highlightRoot.quadData[0][1] : highlightRoot.boxY;
            return (anchorY - height - 4 >= 0) ? (anchorY - height - 4) : (anchorY + 4);
        }
        radius: Theme.radiusSm
        color: Theme.colorDrawingLabelPlate
        antialiasing: true

        Text {
            id: labelTextItem
            anchors.centerIn: parent
            text: highlightRoot.labelText
            textFormat: Text.PlainText
            font.family: highlightRoot.fontFamily
            font.pointSize: Theme.fontSizeMd * 72.0 / 96.0
            font.weight: Theme.fontWeightStrong
            color: highlightRoot.highlightColor
        }
    }
}
