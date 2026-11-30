import QtQuick
import "."

// Warms Qt's pixmap cache for artwork the user is about to land on.
// Decodes at Theme.artDecodeWidth, the same as ArtImage, so the cache
// key (url + size) matches.
//
// A fixed pool of Image slots, not a Repeater over `urls`: a Repeater
// rebuilds every delegate whenever it gets a new array (every cursor move),
// which drops the pixmap references. Qt only keeps ~2 MB of unreferenced
// pixmaps, so that meant re-decoding artwork we already had. Here a slot
// keeps its URL for as long as that URL is still wanted. Only slots whose
// URL dropped out are handed the new ones.
Item {
    id: root
    property var urls: []
    readonly property int poolSize: 6
    visible: false

    onUrlsChanged: _assign()

    function _assign() {
        const want = (urls || []).filter(u => !!u)
        const keep = {}
        const free = []
        for (let i = 0; i < pool.count; i++) {
            const img = pool.itemAt(i)
            if (!img) continue  // still being populated; onItemAdded re-runs
            const cur = img.source.toString()
            if (cur && want.indexOf(cur) >= 0 && !keep[cur]) keep[cur] = true
            else free.push(img)
        }
        for (const u of want) {
            if (keep[u]) continue
            const img = free.shift()
            if (!img) break
            img.source = u
            keep[u] = true
        }
        // Leftover slots let go, which cancels any download still running.
        for (const img of free) img.source = ""
    }

    Repeater {
        id: pool
        model: root.poolSize
        Image {
            asynchronous: true
            cache: true
            sourceSize.width: Theme.artDecodeWidth
        }
        onItemAdded: root._assign()
    }
}
