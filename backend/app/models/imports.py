from sqlalchemy import CheckConstraint, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.instruments.identity import CURRENCIES
from app.models.checks import one_of


class SourceSymbol(Base):
    """The instrument the user says a source's symbol means. It never crosses currencies."""

    __tablename__ = "source_symbols"
    __table_args__ = (
        CheckConstraint(one_of("currency", CURRENCIES)),
        CheckConstraint("right(symbol_id, 4) = '_' || currency"),
    )

    source: Mapped[str] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(primary_key=True)
    currency: Mapped[str] = mapped_column(primary_key=True)
    symbol_id: Mapped[str] = mapped_column(ForeignKey("instruments.symbol_id"), index=True)
