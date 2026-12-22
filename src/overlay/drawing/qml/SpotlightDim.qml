import QtQuick
import QtQuick.Shapes
import "."

// The spotlight dim (#068 P2): one black sheet over the whole layer with a hole for each spotlight,
// painted under every other drawing. `spotlightPath` is the layer's rectangle plus the union of the
// circles (the list model builds it); with the odd-even rule the circles are the holes, so the dim
// stays at one strength however many spotlights overlap. `spotlightOpacity` is the dim's strength
// (0 when there is no spotlight, so nothing is drawn).
Shape {
    id: dim
    objectName: "spotlightDim"

    property string spotlightPath: ""
    property real spotlightOpacity: 0.0

    width: parent ? parent.width : 0
    height: parent ? parent.height : 0
    visible: spotlightOpacity > 0
    opacity: spotlightOpacity

    ShapePath {
        fillRule: ShapePath.OddEvenFill
        fillColor: Theme.colorShadow
        strokeColor: "transparent"
        strokeWidth: -1

        PathSvg { path: dim.spotlightPath }
    }
}
