import QtQuick

Item {
    id: root
    anchors.fill: parent
    property var drawingModel: null
    property string fontFamily: ""
    property real viewWidth: width
    property string primaryColor: ""
    property int squareX: 100
    property int squareY: 100

    Rectangle {
        x: root.squareX
        y: root.squareY
        width: 200
        height: 200
        color: "red"
        opacity: 1.0
    }
}
