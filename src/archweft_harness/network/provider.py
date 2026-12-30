"""Pure in-memory fixtures. No external lookups, URLs to fetch or plugin loading."""

from typing import ClassVar, Protocol


class Provider(Protocol):
    def search(self, query: str, limit: int) -> list[dict[str, str]]: ...

    def read(self, url: str) -> dict: ...


class MockSearch:
    corpus = (
        ("sort", "Python 快速排序算法", "快速排序将元素按基准值分区，再递归处理分区。"),
        ("stable", "Python 稳定排序", "稳定排序保持相等元素的原始相对顺序。"),
        ("queue", "Python 队列", "队列通常按先进先出的顺序处理元素。"),
        ("matrix", "矩阵乘法", "矩阵乘法要求左矩阵的列数与右矩阵的行数一致。"),
    )
    # Ordered lines and related document IDs. No external transport.
    pages: ClassVar[dict[str, tuple[str, tuple[str, ...]]]] = {
        "sort": (
            (
                "快速排序先选择一个元素作为基准。\n"
                "把较小的元素分到左侧，较大的元素分到右侧，再递归处理两侧。\n"
                "例如对 3、1、2 选择 2 为基准，分区后依次为 1、2、3。"
            ),
            ("stable", "queue"),
        ),
        "stable": (
            (
                "稳定排序保持相同键值的记录之间原有的相对顺序。\n"
                "例如先按报名顺序排列学生，再按分数做稳定排序，同分者仍按报名顺序排列。"
            ),
            ("sort",),
        ),
        "queue": (
            (
                "队列通常按先进先出处理元素。\n"
                "依次将 A、B、C 放入队列，第一次取出 A，剩下 B 和 C。任务调度可以使用队列。"
            ),
            ("sort", "matrix"),
        ),
        "matrix": (
            (
                "矩阵乘法要求左矩阵的列数等于右矩阵的行数。\n"
                "两个矩阵的形状分别为 2×3 和 3×4 时，乘积的形状为 2×4。"
            ),
            ("queue",),
        ),
    }

    def read(self, url):
        by_url = {f"https://mock.invalid/{slug}": slug for slug in self.pages}
        if url not in by_url:
            raise ValueError("unknown fixture")
        body, related = self.pages[by_url[url]]
        titles = {slug: title for slug, title, _ in self.corpus}
        return {
            "text": body,
            "links": [
                {
                    "title": titles[key],
                    "url": f"https://mock.invalid/{key}",
                    "source": "mock.invalid",
                }
                for key in related
            ],
        }

    def search(self, query, limit):
        words = query.casefold().split()
        results = []
        for slug, title, summary in self.corpus:
            if all(w in (title + " " + summary).casefold() for w in words):
                results.append(
                    {
                        "title": title,
                        "summary": summary,
                        "url": f"https://mock.invalid/{slug}",
                        "source": "mock.invalid",
                    }
                )
        return results[:limit]
