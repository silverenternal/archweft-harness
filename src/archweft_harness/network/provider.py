"""Pure in-memory fixtures. No external lookups, URLs to fetch or plugin loading."""

from typing import Protocol


class Provider(Protocol):
    def search(self, query: str, limit: int) -> list[dict[str, str]]: ...


class MockSearch:
    corpus = (
        ("sort", "Python 快速排序算法", "快速排序将元素按基准值分区，再递归处理分区。"),
        ("stable", "Python 稳定排序", "稳定排序保持相等元素的原始相对顺序。"),
        ("queue", "Python 队列", "队列通常按先进先出的顺序处理元素。"),
        ("matrix", "矩阵乘法", "矩阵乘法要求左矩阵的列数与右矩阵的行数一致。"),
    )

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
