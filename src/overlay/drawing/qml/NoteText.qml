import QtQuick
import "."

Item {
    id: noteTextRoot

    property var segments: []
    property real maxWidth: 420
    property string fontFamily: Theme.fontFamilyUi
    property real fontPixelSize: -1
    property real fontPointSize: -1
    property int fontWeight: Theme.fontWeightRegular
    property color textColor: Theme.colorDrawingText
    property int textStyle: Text.Normal
    property color styleColor: Theme.colorDrawingPlate
    property bool isCaption: false

    readonly property real effectivePointSize: fontPointSize > 0 ? fontPointSize : (fontPixelSize > 0 ? (fontPixelSize * 72.0 / 96.0) : ((isCaption && typeof root !== "undefined" && root && root.captionFontPx !== undefined) ? (root.captionFontPx * 72.0 / 96.0) : (Theme.fontSize3xl * 72.0 / 96.0)))

    readonly property bool hasFormula: {
        if (!segments) return false;
        for (var i = 0; i < segments.length; ++i) {
            if (segments[i] && segments[i].kind === "math") return true;
        }
        return false;
    }

    readonly property string plainCaptionText: {
        if (!segments || segments.length === 0) return "";
        var res = "";
        for (var i = 0; i < segments.length; ++i) {
            var s = segments[i];
            if (s && s.text) res += s.text;
        }
        return res;
    }

    readonly property var linesData: {
        if (!segments || segments.length === 0) return [];
        var lines = [];
        var curLineItems = [];

        function flushLine() {
            if (curLineItems.length > 0) {
                lines.push({ isDisplay: false, items: curLineItems });
                curLineItems = [];
            }
        }

        for (var i = 0; i < segments.length; ++i) {
            var seg = segments[i];
            if (!seg) continue;
            if (seg.kind === "text") {
                var rawText = String(seg.text || "");
                var textLines = rawText.split("\n");
                for (var l = 0; l < textLines.length; ++l) {
                    if (l > 0) {
                        flushLine();
                    }
                    var textLine = textLines[l];
                    if (textLine.length === 0) continue;
                    var re = /([^\s]+)(\s*)/g;
                    var match;
                    var lastIndex = 0;
                    while ((match = re.exec(textLine)) !== null) {
                        if (match.index > lastIndex) {
                            var lead = textLine.substring(lastIndex, match.index);
                            curLineItems.push({ isMath: false, isDisplay: false, hasUrl: false, text: lead, w: 0, h: 0 });
                        }
                        var word = match[1];
                        var trailing = match[2];
                        if (word.length > 25) {
                            for (var c = 0; c < word.length; c += 25) {
                                var part = word.substring(c, Math.min(c + 25, word.length));
                                if (c + 25 >= word.length) {
                                    part += trailing;
                                }
                                curLineItems.push({ isMath: false, isDisplay: false, hasUrl: false, text: part, w: 0, h: 0 });
                            }
                        } else {
                            curLineItems.push({ isMath: false, isDisplay: false, hasUrl: false, text: match[0], w: 0, h: 0 });
                        }
                        lastIndex = re.lastIndex;
                    }
                    if (lastIndex < textLine.length) {
                        curLineItems.push({ isMath: false, isDisplay: false, hasUrl: false, text: textLine.substring(lastIndex), w: 0, h: 0 });
                    }
                }
            } else if (seg.kind === "math") {
                var hasUrl = Boolean(seg.url && String(seg.url).length > 0);
                var isDisplay = Boolean(seg.display);
                var rawSource = seg.raw || (isDisplay ? ("$$" + seg.source + "$$") : ("$" + seg.source + "$"));
                var w = Number(seg.width || 0);
                var h = Number(seg.height || 0);

                if (isDisplay && !isCaption) {
                    flushLine();
                    lines.push({
                        isDisplay: true,
                        items: [{
                            isMath: true,
                            isDisplay: true,
                            hasUrl: hasUrl,
                            url: seg.url || "",
                            text: rawSource,
                            w: w,
                            h: h
                        }]
                    });
                } else {
                    curLineItems.push({
                        isMath: true,
                        isDisplay: false,
                        hasUrl: hasUrl,
                        url: seg.url || "",
                        text: rawSource,
                        w: w,
                        h: h
                    });
                }
            }
        }
        flushLine();
        return lines;
    }

    readonly property real noteContentWidth: {
        var maxW = 0;
        for (var i = 0; i < linesColumn.children.length; ++i) {
            var c = linesColumn.children[i];
            if (c && c.visible && c.occupiedWidth !== undefined) {
                var w = c.occupiedWidth;
                if (w > maxW) maxW = w;
            }
        }
        return Math.min(maxWidth, Math.max(0, maxW));
    }

    readonly property real contentWidth: {
        if (isCaption) {
            if (!hasFormula) return singleCaptionText.contentWidth;
            return Math.min(maxWidth, captionRow.childrenRect.width);
        }
        return noteContentWidth;
    }

    readonly property real contentHeight: {
        if (isCaption) {
            if (!hasFormula) return singleCaptionText.implicitHeight;
            return captionRow.childrenRect.height;
        }
        return linesColumn.childrenRect.height;
    }

    implicitWidth: contentWidth
    implicitHeight: contentHeight
    width: contentWidth
    height: contentHeight

    // 1. Plain caption single-line Text (100% match with old Caption.qml on main)
    Text {
        id: singleCaptionText
        visible: noteTextRoot.isCaption && !noteTextRoot.hasFormula
        anchors.centerIn: parent
        width: Math.min(implicitWidth, noteTextRoot.maxWidth)
        text: noteTextRoot.plainCaptionText
        textFormat: Text.PlainText
        font.family: noteTextRoot.fontFamily
        font.pointSize: noteTextRoot.effectivePointSize
        font.weight: noteTextRoot.fontWeight
        color: noteTextRoot.textColor
        elide: Text.ElideRight
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
    }

    // 2. Caption with formula (single-line Row)
    Row {
        id: captionRow
        visible: noteTextRoot.isCaption && noteTextRoot.hasFormula
        anchors.centerIn: parent
        spacing: 0

        Repeater {
            model: (noteTextRoot.linesData.length > 0) ? noteTextRoot.linesData[0].items : []

            Item {
                width: modelData.hasUrl ? modelData.w : capWordText.implicitWidth
                height: modelData.hasUrl ? Math.max(modelData.h, capWordText.implicitHeight) : capWordText.implicitHeight

                Image {
                    id: capMathImg
                    visible: modelData.isMath && modelData.hasUrl
                    anchors.verticalCenter: parent.verticalCenter
                    width: modelData.w
                    height: modelData.h
                    source: (modelData && modelData.url) ? modelData.url : ""
                    asynchronous: false
                    cache: false
                }

                Text {
                    id: capWordText
                    visible: !modelData.isMath || !modelData.hasUrl
                    anchors.verticalCenter: parent.verticalCenter
                    text: modelData.text || ""
                    textFormat: Text.PlainText
                    font.family: noteTextRoot.fontFamily
                    font.pointSize: noteTextRoot.effectivePointSize
                    font.weight: noteTextRoot.fontWeight
                    color: noteTextRoot.textColor
                }
            }
        }
    }

    // 3. Text note Column layout (m1: sized to widest line, m2: words bounded)
    Column {
        id: linesColumn
        visible: !noteTextRoot.isCaption
        spacing: 0

        Repeater {
            model: noteTextRoot.linesData

            Item {
                id: lineContainer
                property real occupiedWidth: modelData.isDisplay ? (displayRepeater.count > 0 && displayRepeater.itemAt(0) ? displayRepeater.itemAt(0).width : 0) : flowLine.childrenRect.width
                width: noteTextRoot.contentWidth
                height: modelData.isDisplay ? displayContainer.height : flowLine.childrenRect.height

                // Display formula line (centered in contentWidth)
                Item {
                    id: displayContainer
                    visible: modelData.isDisplay
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: displayRepeater.count > 0 && displayRepeater.itemAt(0) ? displayRepeater.itemAt(0).width : 0
                    height: displayRepeater.count > 0 && displayRepeater.itemAt(0) ? displayRepeater.itemAt(0).height : 0

                    Repeater {
                        id: displayRepeater
                        model: modelData.items

                        Item {
                            width: modelData.hasUrl ? modelData.w : displayFallbackText.implicitWidth
                            height: modelData.hasUrl ? Math.max(modelData.h, displayFallbackText.implicitHeight) : displayFallbackText.implicitHeight

                            Image {
                                id: displayMathImage
                                visible: modelData.isMath && modelData.hasUrl
                                anchors.centerIn: parent
                                width: modelData.w
                                height: modelData.h
                                source: (modelData && modelData.url) ? modelData.url : ""
                                asynchronous: false
                                cache: false
                            }

                            Text {
                                id: displayFallbackText
                                visible: !modelData.isMath || !modelData.hasUrl
                                anchors.centerIn: parent
                                text: modelData.text || ""
                                textFormat: Text.PlainText
                                font.family: noteTextRoot.fontFamily
                                font.pointSize: noteTextRoot.effectivePointSize
                                font.weight: noteTextRoot.fontWeight
                                color: noteTextRoot.textColor
                                style: noteTextRoot.textStyle
                                styleColor: noteTextRoot.styleColor
                            }
                        }
                    }
                }

                // Inline line (Flow of words and inline math)
                Flow {
                    id: flowLine
                    visible: !modelData.isDisplay
                    width: noteTextRoot.maxWidth
                    spacing: 0

                    Repeater {
                        model: modelData.items

                        Item {
                            id: wordItem
                            width: modelData.hasUrl ? modelData.w : wordText.implicitWidth
                            height: modelData.hasUrl ? Math.max(modelData.h, wordText.implicitHeight) : wordText.implicitHeight

                            Image {
                                id: inlineMathImage
                                visible: modelData.isMath && modelData.hasUrl
                                anchors.verticalCenter: parent.verticalCenter
                                width: modelData.w
                                height: modelData.h
                                source: (modelData && modelData.url) ? modelData.url : ""
                                asynchronous: false
                                cache: false
                            }

                            Text {
                                id: wordText
                                visible: !modelData.isMath || !modelData.hasUrl
                                anchors.verticalCenter: parent.verticalCenter
                                text: modelData.text || ""
                                width: Math.min(implicitWidth, noteTextRoot.maxWidth)
                                wrapMode: Text.WrapAnywhere
                                textFormat: Text.PlainText
                                font.family: noteTextRoot.fontFamily
                                font.pointSize: noteTextRoot.effectivePointSize
                                font.weight: noteTextRoot.fontWeight
                                color: noteTextRoot.textColor
                                style: noteTextRoot.textStyle
                                styleColor: noteTextRoot.styleColor
                            }
                        }
                    }
                }
            }
        }
    }
}
