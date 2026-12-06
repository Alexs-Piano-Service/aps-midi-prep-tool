"""Localized controls and reports for listing the contents of disk images."""

_LANGUAGES = ("es", "fr", "de", "it", "pt-BR", "bg", "nl", "pl", "ja", "ko", "zh-Hans")


def _translations(*values):
    if len(values) != len(_LANGUAGES):
        raise ValueError("Song list copy must cover every language.")
    return dict(zip(_LANGUAGES, values))


SONG_LIST_TRANSLATIONS = {
    "Select Images...": _translations(
        "Seleccionar imágenes...", "Sélectionner des images...", "Images auswählen...",
        "Seleziona immagini...", "Selecionar imagens...", "Избор на образи...",
        "Images selecteren...", "Wybierz obrazy...", "イメージを選択...",
        "이미지 선택...", "选择映像...",
    ),
    "Current List": _translations(
        "Lista actual", "Liste actuelle", "Aktuelle Liste", "Elenco attuale",
        "Lista atual", "Текущ списък", "Huidige lijst", "Bieżąca lista",
        "現在のリスト", "현재 목록", "当前列表",
    ),
    "Include filenames": _translations(
        "Incluir nombres de archivo", "Inclure les noms de fichiers", "Dateinamen einbeziehen",
        "Includi nomi dei file", "Incluir nomes de arquivos", "Включване на имената на файловете",
        "Bestandsnamen opnemen", "Uwzględnij nazwy plików", "ファイル名を含める",
        "파일 이름 포함", "包含文件名",
    ),
    "Print...": _translations(
        "Imprimir...", "Imprimer...", "Drucken...", "Stampa...", "Imprimir...",
        "Печат...", "Afdrukken...", "Drukuj...", "印刷...", "인쇄...", "打印...",
    ),
    "Choose images to list their songs and files.": _translations(
        "Selecciona imágenes para listar sus canciones y archivos.",
        "Choisissez des images pour lister leurs morceaux et fichiers.",
        "Wählen Sie Images aus, um deren Songs und Dateien aufzulisten.",
        "Scegli le immagini per elencarne i brani e i file.",
        "Escolha imagens para listar suas músicas e arquivos.",
        "Изберете образи, за да видите списък с песните и файловете им.",
        "Kies images om hun nummers en bestanden weer te geven.",
        "Wybierz obrazy, aby wyświetlić ich utwory i pliki.",
        "イメージを選択すると、収録曲とファイルを一覧表示します。",
        "이미지를 선택하여 곡과 파일 목록을 확인하세요.",
        "选择映像以列出其中的曲目和文件。",
    ),
    "Select Images for Song List": _translations(
        "Seleccionar imágenes para la lista de canciones",
        "Sélectionner les images pour la liste des morceaux",
        "Images für die Songliste auswählen", "Seleziona immagini per l’elenco dei brani",
        "Selecionar imagens para a lista de músicas", "Избор на образи за списъка с песни",
        "Images voor de songlijst selecteren", "Wybierz obrazy do listy utworów",
        "曲リスト用のイメージを選択", "곡 목록에 사용할 이미지 선택", "选择用于曲目列表的映像",
    ),
    "Save List...": _translations(
        "Guardar lista...", "Enregistrer la liste...", "Liste speichern...",
        "Salva elenco...", "Salvar lista...", "Запазване на списъка...",
        "Lijst opslaan...", "Zapisz listę...", "リストを保存...", "목록 저장...", "保存列表...",
    ),
    "Save Song List": _translations(
        "Guardar lista de canciones", "Enregistrer la liste des morceaux", "Songliste speichern",
        "Salva elenco dei brani", "Salvar lista de músicas", "Запазване на списъка с песни",
        "Songlijst opslaan", "Zapisz listę utworów", "曲リストを保存", "곡 목록 저장", "保存曲目列表",
    ),
    "Text files (*.txt);;All Files (*)": _translations(
        "Archivos de texto (*.txt);;Todos los archivos (*)",
        "Fichiers texte (*.txt);;Tous les fichiers (*)",
        "Textdateien (*.txt);;Alle Dateien (*)",
        "File di testo (*.txt);;Tutti i file (*)",
        "Arquivos de texto (*.txt);;Todos os arquivos (*)",
        "Текстови файлове (*.txt);;Всички файлове (*)",
        "Tekstbestanden (*.txt);;Alle bestanden (*)",
        "Pliki tekstowe (*.txt);;Wszystkie pliki (*)",
        "テキストファイル (*.txt);;すべてのファイル (*)",
        "텍스트 파일 (*.txt);;모든 파일 (*)", "文本文件 (*.txt);;所有文件 (*)",
    ),
    "Image: {path}": _translations(
        "Imagen: {path}", "Image : {path}", "Image: {path}", "Immagine: {path}",
        "Imagem: {path}", "Образ: {path}", "Image: {path}", "Obraz: {path}",
        "イメージ: {path}", "이미지: {path}", "映像：{path}",
    ),
    "Folder: {path}": _translations(
        "Carpeta: {path}", "Dossier : {path}", "Ordner: {path}", "Cartella: {path}",
        "Pasta: {path}", "Папка: {path}", "Map: {path}", "Folder: {path}",
        "フォルダー: {path}", "폴더: {path}", "文件夹：{path}",
    ),
    "{count} song(s)": _translations(
        "{count} canción(es)", "{count} morceau(x)", "{count} Song(s)", "{count} brani",
        "{count} música(s)", "{count} песни", "{count} nummer(s)", "Liczba utworów: {count}",
        "{count}曲", "{count}곡", "{count} 首曲目",
    ),
    "Other files:": _translations(
        "Otros archivos:", "Autres fichiers :", "Andere Dateien:", "Altri file:",
        "Outros arquivos:", "Други файлове:", "Andere bestanden:", "Inne pliki:",
        "その他のファイル:", "기타 파일:", "其他文件：",
    ),
    "No songs found.": _translations(
        "No se encontraron canciones.", "Aucun morceau trouvé.", "Keine Songs gefunden.",
        "Nessun brano trovato.", "Nenhuma música encontrada.", "Няма намерени песни.",
        "Geen nummers gevonden.", "Nie znaleziono utworów.", "曲が見つかりませんでした。",
        "곡을 찾을 수 없습니다.", "未找到曲目。",
    ),
    "Listing selected images...": _translations(
        "Listando las imágenes seleccionadas...", "Lecture des images sélectionnées...",
        "Ausgewählte Images werden aufgelistet...", "Elenco delle immagini selezionate in corso...",
        "Listando as imagens selecionadas...", "Изготвяне на списък от избраните образи...",
        "Geselecteerde images worden uitgelezen...", "Odczytywanie wybranych obrazów...",
        "選択したイメージの内容を一覧表示中...", "선택한 이미지의 목록을 만드는 중...",
        "正在列出所选映像的内容...",
    ),
    "{count} image(s), {songs} song(s), {failed} failed.": _translations(
        "{count} imagen(es), {songs} canción(es), {failed} con errores.",
        "{count} image(s), {songs} morceau(x), {failed} échec(s).",
        "{count} Image(s), {songs} Song(s), {failed} fehlgeschlagen.",
        "{count} immagini, {songs} brani, {failed} non riuscite.",
        "{count} imagem(ns), {songs} música(s), {failed} com falha.",
        "{count} образа, {songs} песни, {failed} неуспешни.",
        "{count} image(s), {songs} nummer(s), {failed} mislukt.",
        "Obrazy: {count}, utwory: {songs}, niepowodzenia: {failed}.",
        "イメージ{count}件、{songs}曲、失敗{failed}件。",
        "이미지 {count}개, {songs}곡, 실패 {failed}개.",
        "{count} 个映像，{songs} 首曲目，{failed} 个失败。",
    ),
    "Listing cancelled. Completed images are shown below.": _translations(
        "Listado cancelado. Las imágenes completadas se muestran abajo.",
        "Lecture annulée. Les images déjà traitées sont affichées ci-dessous.",
        "Auflistung abgebrochen. Bereits gelesene Images werden unten angezeigt.",
        "Elenco annullato. Le immagini completate sono mostrate qui sotto.",
        "Listagem cancelada. As imagens concluídas são mostradas abaixo.",
        "Изготвянето на списъка е отменено. Обработените образи са показани по-долу.",
        "Uitlezen geannuleerd. Verwerkte images worden hieronder weergegeven.",
        "Odczytywanie anulowane. Poniżej pokazano ukończone obrazy.",
        "一覧表示をキャンセルしました。処理済みのイメージを下に表示しています。",
        "목록 작성을 취소했습니다. 완료된 이미지는 아래에 표시됩니다.",
        "已取消列出内容。已完成的映像显示在下方。",
    ),
    "Could not save the song list: {error}": _translations(
        "No se pudo guardar la lista de canciones: {error}",
        "Impossible d’enregistrer la liste des morceaux : {error}",
        "Die Songliste konnte nicht gespeichert werden: {error}",
        "Impossibile salvare l’elenco dei brani: {error}",
        "Não foi possível salvar a lista de músicas: {error}",
        "Списъкът с песни не можа да бъде запазен: {error}",
        "De songlijst kon niet worden opgeslagen: {error}",
        "Nie udało się zapisać listy utworów: {error}",
        "曲リストを保存できませんでした: {error}",
        "곡 목록을 저장할 수 없습니다: {error}", "无法保存曲目列表：{error}",
    ),
    "Song list saved to {path}.": _translations(
        "Lista de canciones guardada en {path}.", "Liste des morceaux enregistrée dans {path}.",
        "Songliste in {path} gespeichert.", "Elenco dei brani salvato in {path}.",
        "Lista de músicas salva em {path}.", "Списъкът с песни е запазен в {path}.",
        "Songlijst opgeslagen in {path}.", "Lista utworów zapisana w {path}.",
        "曲リストを{path}に保存しました。", "곡 목록을 {path}에 저장했습니다.",
        "曲目列表已保存至 {path}。",
    ),
    "Warnings": _translations(
        "Advertencias", "Avertissements", "Warnungen", "Avvisi", "Avisos", "Предупреждения",
        "Waarschuwingen", "Ostrzeżenia", "警告", "경고", "警告",
    ),
    "Error": _translations(
        "Error", "Erreur", "Fehler", "Errore", "Erro", "Грешка",
        "Fout", "Błąd", "エラー", "오류", "错误",
    ),
}
