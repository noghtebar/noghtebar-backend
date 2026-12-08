(() => {
    const previews = new WeakMap();
    const raster = /\.(?:jpe?g|png|webp)$/i;

    function clear(input) {
        const previous = previews.get(input);
        if (!previous) return;
        previous.urls.forEach((url) => URL.revokeObjectURL(url));
        previous.gallery.remove();
        previews.delete(input);
    }

    document.addEventListener("change", ({ target }) => {
        if (!(target instanceof HTMLInputElement) || target.type !== "file") return;
        clear(target);
        const files = Array.from(target.files ?? []).filter((file) => raster.test(file.name));
        if (!files.length) return;
        const gallery = document.createElement("div");
        gallery.className = "alamut-photo-gallery";
        const urls = files.map((file) => {
            const url = URL.createObjectURL(file);
            const image = document.createElement("img");
            image.className = "alamut-attachment-image";
            image.src = url;
            image.alt = "پیش‌نمایش " + file.name;
            gallery.append(image);
            return url;
        });
        target.insertAdjacentElement("afterend", gallery);
        previews.set(target, { gallery, urls });
    });

    document.addEventListener("reset", ({ target }) => {
        target.querySelectorAll('input[type="file"]').forEach(clear);
    });
})();
