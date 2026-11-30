import QtQuick
import "."

// Ring spinner (.spinner / .eyebrow-spinner). Drawn once on a Canvas,
// then spun with a RotationAnimator on the render thread.
Item {
    id: root
    property real ring: 2
    implicitWidth: 28; implicitHeight: 28
    Canvas {
        id: c
        anchors.fill: parent
        antialiasing: true
        onPaint: {
            const ctx = getContext("2d")
            ctx.reset()
            const r = width / 2 - root.ring / 2
            ctx.lineWidth = root.ring
            ctx.strokeStyle = Theme.paperFaint
            ctx.beginPath(); ctx.arc(width / 2, height / 2, r, 0, Math.PI * 2); ctx.stroke()
            ctx.strokeStyle = Theme.accent
            ctx.beginPath(); ctx.arc(width / 2, height / 2, r, -Math.PI * 0.75, -Math.PI * 0.25); ctx.stroke()
        }
        RotationAnimator on rotation {
            from: 0; to: 360; duration: 900
            loops: Animation.Infinite
            running: root.visible
        }
    }
}
