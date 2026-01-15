from pydantic import BaseModel, Field, ConfigDict, field_validator
from typing import Optional, Any, Union
from bson import ObjectId

class UserActivity(BaseModel):
    id: Optional[Union[str, ObjectId]] = Field(alias="_id", default=None)

    @field_validator('id', mode='before')
    @classmethod
    def convert_objectid_to_str(cls, v):
        if isinstance(v, ObjectId):
            return str(v)
        return v
    proxyWallet: Optional[str] = None
    timestamp: Optional[int] = None
    conditionId: Optional[str] = None
    type: Optional[str] = None
    size: Optional[float] = None
    usdcSize: Optional[float] = None
    transactionHash: Optional[str] = None
    price: Optional[float] = None
    asset: Optional[str] = None
    side: Optional[str] = None
    outcomeIndex: Optional[int] = None
    title: Optional[str] = None
    slug: Optional[str] = None
    icon: Optional[str] = None
    eventSlug: Optional[str] = None
    outcome: Optional[str] = None
    name: Optional[str] = None
    pseudonym: Optional[str] = None
    bio: Optional[str] = None
    profileImage: Optional[str] = None
    profileImageOptimized: Optional[str] = None
    bot: Optional[bool] = False
    botExcutedTime: Optional[int] = 0
    myBoughtSize: Optional[float] = 0.0

    model_config = ConfigDict(
        populate_by_name=True,
        arbitrary_types_allowed=True,
        json_encoders={ObjectId: str}
    )

class UserPosition(BaseModel):
    id: Optional[Union[str, ObjectId]] = Field(alias="_id", default=None)

    @field_validator('id', mode='before')
    @classmethod
    def convert_objectid_to_str(cls, v):
        if isinstance(v, ObjectId):
            return str(v)
        return v
    proxyWallet: Optional[str] = None
    asset: Optional[str] = None
    conditionId: Optional[str] = None
    size: Optional[float] = None
    avgPrice: Optional[float] = None
    initialValue: Optional[float] = None
    currentValue: Optional[float] = None
    cashPnl: Optional[float] = None
    percentPnl: Optional[float] = None
    totalBought: Optional[float] = None
    realizedPnl: Optional[float] = None
    percentRealizedPnl: Optional[float] = None
    curPrice: Optional[float] = None
    redeemable: Optional[bool] = None
    mergeable: Optional[bool] = None
    title: Optional[str] = None
    slug: Optional[str] = None
    icon: Optional[str] = None
    eventSlug: Optional[str] = None
    outcome: Optional[str] = None
    outcomeIndex: Optional[int] = None
    oppositeOutcome: Optional[str] = None
    oppositeAsset: Optional[str] = None
    endDate: Optional[str] = None
    negativeRisk: Optional[bool] = None

    model_config = ConfigDict(
        populate_by_name=True,
        arbitrary_types_allowed=True,
        json_encoders={ObjectId: str}
    )
