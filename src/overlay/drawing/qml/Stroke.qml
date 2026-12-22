import QtQuick
import QtQuick.Shapes
import QtQuick.Effects
import "."
import "effects"

// A line (arrow heads at neither, either or both ends), polyline, polygon, smooth curve, ellipse or
// mark (underline or strike-through) (#068 P1, P2). One Shape the size of the layer: the shaft, then
// up to two filled arrow heads; under it, when the glow effect is on, a blurred copy sized to the
// stroke's bounds. Geometry is overlay-local pixels; `geometry.svg` is the outline's path data,
// `geometry.shaft_svg` (a headed line) the shaft stopped a pixel inside its heads,
// `geometry.heads_points` the head triangles, `geometry.bounds` the box around it all and
// `geometry.label_at` (an ellipse or mark) where the label hangs from. The list model computes them.
Item {
    id: strokeRoot

    property var geometry: (typeof model !== "undefined" && model && model.geometry) ? model.geometry : ({})
    property var props: (typeof model !== "undefined" && model && model.props) ? model.props : ({})
    property string fontFamily: (typeof root !== "undefined" && root && root.fontFamily) ? root.fontFamily : Theme.fontFamilyUi
    property var effects: (typeof model !== "undefined" && model && model.effects) ? model.effects : []
    property string drawingState: (typeof model !== "undefined" && model && model.drawingState) ? model.drawingState : "shown"
    property real layerWidth: (typeof root !== "undefined" && root && root.width > 0) ? root.width : 0
    property real layerHeight: (typeof root !== "undefined" && root && root.height > 0) ? root.height : 0

    function findEffect(kind) {
        if (!effects) return null;
        for (var i = 0; i < effects.length; ++i) {
            if (effects[i].type === kind) return effects[i];
        }
        return null;
    }

    function headPolygon(index) {
        var heads = geometry && geometry.heads_points ? geometry.heads_points : [];
        var head = heads[index];
        if (!head || head.length < 3) return [];
        return [Qt.point(head[0][0], head[0][1]), Qt.point(head[1][0], head[1][1]),
                Qt.point(head[2][0], head[2][1]), Qt.point(head[0][0], head[0][1])];
    }

    readonly property var points: (geometry && geometry.points) ? geometry.points : []
    readonly property string svg: (geometry && geometry.svg) ? String(geometry.svg) : ""
    readonly property string shaftSvg: (geometry && geometry.shaft_svg) ? String(geometry.shaft_svg) : svg
    readonly property var bounds: (geometry && geometry.bounds) ? geometry.bounds : [0, 0, 0, 0]
    readonly property real widthPx: (geometry && geometry.width_px !== undefined) ? Number(geometry.width_px) : 3
    readonly property bool isLine: points.length === 2 && geometry.heads !== undefined
    readonly property string labelText: props && props.label ? String(props.label) : ""
    readonly property color baseColor: (props && props.color) ? props.color : Theme.colorDrawingHighlight

    readonly property int rendererType: strokeShape.preferredRendererType
    readonly property var fadeData: findEffect("fade")
    readonly property var glowData: findEffect("glow")
    readonly property var drawOnData: findEffect("draw_on")
    readonly property var colourToData: findEffect("colour_to")

    readonly property color strokeColor: (colourToData && colourToLoader.item) ? colourToLoader.item.currentColor : baseColor
    readonly property real glowRadius: (glowData && glowData.radius !== undefined) ? Number(glowData.radius) : 12
    readonly property color glowColor: (glowData && glowData.colour !== undefined && glowData.colour !== "") ? glowData.colour : strokeColor
    readonly property real drawOnMs: (drawOnData && drawOnData.duration_ms !== undefined) ? Number(drawOnData.duration_ms) : Theme.motionDurationDrawOn

    // The heads appear when the shaft has finished drawing on; without draw-on they are there at once.
    property real headsOpacity: drawOnData !== null ? 0.0 : 1.0

    // The label hangs from `label_at` (an ellipse's top, a mark's box top centre), else a line's midpoint
    // and a path's last point.
    readonly property bool hasLabelAt: geometry && geometry.label_at !== undefined
    readonly property real anchorX: hasLabelAt ? geometry.label_at[0] : (points.length < 1 ? 0
        : (isLine ? (points[0][0] + points[1][0]) / 2 : points[points.length - 1][0]))
    readonly property real anchorY: hasLabelAt ? geometry.label_at[1] : (points.length < 1 ? 0
        : (isLine ? (points[0][1] + points[1][1]) / 2 : points[points.length - 1][1]))

    width: layerWidth
    height: layerHeight

    Fade {
        id: fadeEffect
        effectData: strokeRoot.fadeData
        drawingState: strokeRoot.drawingState
    }

    Loader {
        id: colourToLoader
        active: strokeRoot.colourToData !== null
        sourceComponent: ColourTo {
            effectData: strokeRoot.colourToData
            fromColor: strokeRoot.baseColor
        }
    }

    SequentialAnimation {
        id: headsAnimation
        objectName: "headsAnimation"
        running: strokeRoot.drawOnData !== null && strokeRoot.drawingState !== "leaving"
        PauseAnimation { duration: Math.max(0, strokeRoot.drawOnMs) }
        NumberAnimation {
            target: strokeRoot
            property: "headsOpacity"
            to: 1.0
            duration: Theme.motionDurationInstant
        }
    }

    // Glow: a blurred copy of the stroke (as effects/Glow.qml does for highlights and markers), built
    // only while the glow effect is on and sized to the stroke's bounds, never to the layer. The copy
    // is a hidden Item at `bounds`; it follows the shaft's trim and the heads' opacity, so it draws
    // on with the stroke, and it fades with strokeRoot.
    Loader {
        id: glowLoader
        objectName: "glowLoader"
        active: strokeRoot.glowData !== null

        sourceComponent: Item {
            objectName: "strokeGlow"
            x: strokeRoot.bounds[0]
            y: strokeRoot.bounds[1]
            width: strokeRoot.bounds[2]
            height: strokeRoot.bounds[3]

            Item {
                id: glowSource
                anchors.fill: parent
                visible: false

                Shape {
                    x: -strokeRoot.bounds[0]
                    y: -strokeRoot.bounds[1]
                    width: strokeRoot.layerWidth
                    height: strokeRoot.layerHeight
                    preferredRendererType: Shape.CurveRenderer
                    asynchronous: false

                    ShapePath {
                        strokeColor: strokeRoot.glowColor
                        strokeWidth: strokeRoot.widthPx + 2
                        fillColor: "transparent"
                        capStyle: ShapePath.RoundCap
                        joinStyle: ShapePath.RoundJoin
                        trim.start: 0.0
                        trim.end: shaftPath.trim.end

                        PathSvg { path: strokeRoot.shaftSvg }
                    }

                    ShapePath {
                        strokeColor: "transparent"
                        strokeWidth: 1
                        fillColor: strokeRoot.headPolygon(0).length > 0
                            ? Qt.rgba(strokeRoot.glowColor.r, strokeRoot.glowColor.g, strokeRoot.glowColor.b, strokeRoot.headsOpacity)
                            : "transparent"
                        joinStyle: ShapePath.RoundJoin

                        PathPolyline { path: strokeRoot.headPolygon(0) }
                    }

                    ShapePath {
                        strokeColor: "transparent"
                        strokeWidth: 1
                        fillColor: strokeRoot.headPolygon(1).length > 0
                            ? Qt.rgba(strokeRoot.glowColor.r, strokeRoot.glowColor.g, strokeRoot.glowColor.b, strokeRoot.headsOpacity)
                            : "transparent"
                        joinStyle: ShapePath.RoundJoin

                        PathPolyline { path: strokeRoot.headPolygon(1) }
                    }
                }
            }

            MultiEffect {
                objectName: "strokeGlowEffect"
                anchors.fill: parent
                source: glowSource
                blurEnabled: true
                blur: 1.0
                blurMax: Math.max(1, strokeRoot.glowRadius * 2)
            }
        }
    }

    Shape {
        id: strokeShape
        objectName: "strokeShape"
        width: strokeRoot.layerWidth
        height: strokeRoot.layerHeight
        preferredRendererType: Shape.CurveRenderer
        asynchronous: false

        ShapePath {
            id: shaftPath
            objectName: "shaftPath"
            strokeColor: strokeRoot.strokeColor
            strokeWidth: strokeRoot.widthPx
            fillColor: "transparent"
            capStyle: ShapePath.RoundCap
            joinStyle: ShapePath.RoundJoin
            trim.start: 0.0
            trim.end: strokeRoot.drawOnData !== null ? 0.0 : 1.0

            NumberAnimation on trim.end {
                id: drawOnAnimation
                objectName: "drawOnAnimation"
                from: 0.0
                to: 1.0
                duration: Math.max(0, strokeRoot.drawOnMs)
                running: strokeRoot.drawOnData !== null && strokeRoot.drawingState !== "leaving"
            }

            PathSvg { path: strokeRoot.shaftSvg }
        }

        ShapePath {
            id: headPath0
            objectName: "headPath0"
            strokeColor: "transparent"
            strokeWidth: 1
            fillColor: strokeRoot.headPolygon(0).length > 0
                ? Qt.rgba(strokeRoot.strokeColor.r, strokeRoot.strokeColor.g, strokeRoot.strokeColor.b, strokeRoot.headsOpacity)
                : "transparent"
            joinStyle: ShapePath.RoundJoin

            PathPolyline { path: strokeRoot.headPolygon(0) }
        }

        ShapePath {
            id: headPath1
            objectName: "headPath1"
            strokeColor: "transparent"
            strokeWidth: 1
            fillColor: strokeRoot.headPolygon(1).length > 0
                ? Qt.rgba(strokeRoot.strokeColor.r, strokeRoot.strokeColor.g, strokeRoot.strokeColor.b, strokeRoot.headsOpacity)
                : "transparent"
            joinStyle: ShapePath.RoundJoin

            PathPolyline { path: strokeRoot.headPolygon(1) }
        }
    }

    // Chip, as the highlight's: above the anchor, or below it when there is no room above, and kept
    // inside the layer's width.
    Rectangle {
        id: chip
        objectName: "chip"
        visible: strokeRoot.labelText.length > 0
        width: labelTextItem.implicitWidth + 14
        height: labelTextItem.implicitHeight + 6
        x: {
            var wanted = strokeRoot.anchorX - width / 2;
            var limit = strokeRoot.layerWidth > 0 ? strokeRoot.layerWidth - width : wanted;
            return Math.max(0, Math.min(wanted, limit));
        }
        y: {
            var above = strokeRoot.anchorY - height - 8;
            return above >= 0 ? above : strokeRoot.anchorY + 8;
        }
        radius: Theme.radiusSm
        color: Theme.colorDrawingLabelPlate
        antialiasing: true

        Text {
            id: labelTextItem
            anchors.centerIn: parent
            text: strokeRoot.labelText
            textFormat: Text.PlainText
            font.family: strokeRoot.fontFamily
            font.pointSize: Theme.fontSizeMd * 72.0 / 96.0
            font.weight: Theme.fontWeightStrong
            color: strokeRoot.strokeColor
        }
    }
}
